#!/usr/bin/env python3
"""Fund self-calculated real-time valuation MVP.

Estimation: est_change_pct = sum(weight_i% * stock_change_i%) / 100 over
disclosed top-10 holdings; est_nav = latest official NAV * (1 + est/100).
Data: Eastmoney (search / official NAV / holdings), Sina (stock quotes).
All upstream calls go through the backend with global caches.
"""
import asyncio
import gzip
import hashlib
import io
import ipaddress
import hmac
import json
import logging
import math
import os
import random
import re
import secrets
import shutil
import smtplib
import sqlite3
import threading
import time
import unicodedata
import zipfile
from email.message import EmailMessage
from contextlib import asynccontextmanager, contextmanager
import contextvars
from typing import Optional
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo
from pathlib import Path

import httpx
from fastapi import Cookie, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

# 大A晴雨表原生集成（2026-12-12）：barometer 包采集+打分，读数存本库。
from barometer import runner as _barometer_runner
from barometer import store as _barometer_store
from barometer.trading_calendar import is_trading_day as _barometer_is_trading_day

# 上游接口统一管理（2026-12-18）：登记表/预算/熔断/静默/降速单一事实源
# 在 upstream_registry.py；本文件所有上游调用经 _upstream_manager 放行。
import upstream_registry as _upstream_reg
_upstream_manager = _upstream_reg.manager

# Some environments set NO_PROXY with IPv6 entries that crash httpx URL parsing;
# normalize to a simple value (harmless where no proxy is configured).
for _k in ("NO_PROXY", "no_proxy"):
    if os.environ.get(_k):
        os.environ[_k] = "localhost,127.0.0.1"

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "fund.db"
STATIC_DIR = BASE_DIR / "static"
APP_VERSION = "v3.6.0"  # keep in sync with the footer in static/index.html

# --- Email verification codes (v1.4.0, feature-flagged in v1.4.0) ---
# EMAIL_AUTH=1 enables email-code registration / reset / bind. Default OFF:
# registration is username+password only, so a broken SMTP setup can never
# block customers from registering.
EMAIL_AUTH = os.environ.get("EMAIL_AUTH", "0").strip() == "1"
# Ranking-fund prewarm backfill (v1.4.2): kill switch + rate limit
# (funds processed per minute; the worker is strictly sequential).
PREWARM_ENABLED = os.environ.get("PREWARM_ENABLED", "1").strip() != "0"
try:
    PREWARM_PER_MIN = float(os.environ.get("PREWARM_PER_MIN", "1") or 1)
except ValueError:
    PREWARM_PER_MIN = 1.0
if PREWARM_PER_MIN <= 0:
    PREWARM_PER_MIN = 1.0
# Tonghuashun fuyao official API (v1.4.7): independent fallback source for
# fund NAV / holdings / stock position when Eastmoney fails. The key comes
# from the environment only (never committed); unset = fallback disabled.
FUYAO_API_KEY = os.environ.get("FUYAO_API_KEY", "").strip()
FUYAO_ENABLED = bool(FUYAO_API_KEY)
FUYAO_BASE = "https://fuyao.aicubes.cn"
# OCR.space screenshot recognition for holdings import (2026-12-01):
# POST /api/holdings/ocr sends the uploaded screenshot to OCR.space
# and parses fund codes / amounts / profits out of the recognized
# text. The key comes from the environment only (never committed);
# unset = the endpoint answers 503. Free tier: 25,000 calls/month,
# 500/day/IP, 1MB per file.
OCRSPACE_API_KEY = os.environ.get("OCRSPACE_API_KEY", "").strip()
OCRSPACE_API_URL = "https://api.ocr.space/parse/image"
OCRSPACE_MAX_FILE_BYTES = 1 * 1024 * 1024  # free-tier per-file limit
# SMTP config comes from environment variables only (never committed).
# When SMTP_HOST is empty the app runs in LOG MODE: codes are written to
# the server log instead of being emailed, so the flow is testable before
# real SMTP is configured on the deployment host.
SMTP_HOST = os.environ.get("SMTP_HOST", "").strip()
SMTP_PORT = int(os.environ.get("SMTP_PORT", "465") or 465)
SMTP_USER = os.environ.get("SMTP_USER", "").strip()
SMTP_PASS = os.environ.get("SMTP_PASS", "")
SMTP_FROM = os.environ.get("SMTP_FROM", "").strip() or SMTP_USER
_smtp_ssl_env = os.environ.get("SMTP_SSL", "").strip()
SMTP_SSL = (_smtp_ssl_env == "1") if _smtp_ssl_env else (SMTP_PORT == 465)
EMAIL_CODE_TTL = 600        # seconds a code stays valid
EMAIL_CODE_COOLDOWN = 60    # seconds between sends (same email+purpose)
EMAIL_CODE_DAILY_MAX = 10   # sends per email per day (all purposes)
EMAIL_CODE_MAX_ATTEMPTS = 5
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# Drift monitor v1 (2026-12-03): flag a fund when its stored beta
# backtest MAE exceeds this many percentage points. Defined up
# here because /api/admin/drift (below) uses it as a default arg.
DRIFT_THRESHOLD_PCT = 1.0
logger = logging.getLogger("fund-valuation")
BACKUP_DIR = DB_PATH.parent / "backups"
FEEDBACK_DIR = BASE_DIR / "feedback_shots"  # feedback screenshots: files on disk, paths in DB
BACKUP_KEEP = 10
# New backups are gzip-compressed (.db.gz); legacy plain .db backups from
# v1.4.0 remain listable/downloadable/restorable.
BACKUP_NAME_RE = re.compile(r"^fund-backup-\d{8}-\d{6}\.db(\.gz)?$")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
FUND_CODE_RE = re.compile(r"^\d{6}$")
QUOTE_TTL = 45          # seconds, in-memory global cache
SINA_QUOTE_CHUNK = 200  # max symbols per hq.sinajs request (2026-12-15:
                        # one ~900-symbol URL truncates/throttles and
                        # HK/US silently fall through to delayed Yahoo)
NAV_TTL = 600           # seconds, DB cache
HOLDINGS_TTL = 86400    # seconds, DB cache
FUND_TYPE_TTL = 30 * 86400  # seconds, DB cache (fund type rarely changes)
HOLDER_TTL = 7 * 86400       # seconds, DB cache for fund holder counts (v1.5.0)
NAV_HISTORY_TTL = 86400     # seconds, DB cache for detail-page NAV history (v1.5.0)
SECTOR_FLOW_TTL = 60        # seconds, sector fund-flow board cache (v1.5.0; 东财主源/腾讯兜底)
STOCK_FLOW_TTL = 300        # seconds, Tencent stock fund-flow board cache (全市场分页快照，低频)
# Perf tier 1 (2026-11-27): shared HTTP pool / breaker / memos.
_UPSTREAM_MAX_CONC = 20   # global cap on concurrent upstream HTTP calls
# Per-source budget/concurrency/breaker/timeout live in
# upstream_registry.SPECS (single source of truth, 2026-12-18). Tencent
# keeps its 12-fail/15s breaker there: the generic 3-fail/60s breaker
# turned a brief WAF burst into a full minute of Yahoo fallback in
# production (2026-12-15).
_UPSTREAM_BREAKER_OVERRIDES = {
    spec.key: (spec.breaker_fails, spec.breaker_secs)
    for spec in _upstream_reg.SPECS
    if (spec.breaker_fails, spec.breaker_secs) != (3, 60)}
_UPSTREAM_RETRY_BACKOFF = 0.5  # one retry (connect errors only), seconds
_HOLDINGS_MEMO_TTL = 600     # in-memory holdings memo (DB cache behind it: 24h)
_INDUSTRY_MEMO_TTL = 3600    # in-memory industry memo (DB cache behind it: 30d)
_FTYPE_MEMO_TTL = 3600       # in-memory fund-type memo (DB cache behind it: 30d)
HS300_SECID = "1.000300"    # 沪深300 index secid for the detail-page benchmark curve
SESSION_DAYS = 30

@asynccontextmanager
async def lifespan(_app):
    # 上游静默起算：部署后立即落库 7 天静默期，不等第一请求/看管理页。
    _upstream_manager.snapshot()
    # Ranking caches warm in the background (see _rank_warm_loop); startup
    # itself never waits on upstream fetches. The quote warmer keeps the
    # in-memory quote cache hot so first page loads don't wait on Sina.
    tasks = [asyncio.create_task(_rank_warm_loop()),
             asyncio.create_task(_quote_warm_loop()),
             asyncio.create_task(_trends_warm_loop()),
             asyncio.create_task(_backup_loop()),
             asyncio.create_task(_beta_loop()),
             asyncio.create_task(_beta_backfill_loop()),
             asyncio.create_task(_prewarm_loop()),
             asyncio.create_task(_market_cn_refresh_loop()),
             asyncio.create_task(_est_warm_loop()),
             asyncio.create_task(_etf_flow_loop()),
             asyncio.create_task(_barometer_loop()),
             asyncio.create_task(_sector_theme_loop())]
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()
        await _close_http_client()


app = FastAPI(title="Fund Valuation MVP", lifespan=lifespan)


# 上游静默状态落库（push2 系 7 天静默/试探/低频接回，重启不丢）。
# registry 不碰 DB，由这里注入 persist 回调并在 init_db 时载入。
def _persist_upstream_silence(state: dict) -> None:
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS upstream_state("
            "key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute(
            "INSERT INTO upstream_state(key, value) VALUES('silence', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(state),))
        conn.commit()
    finally:
        conn.close()


_upstream_manager.set_persist(_persist_upstream_silence)


# ---------------------------------------------------------------- DB
def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS sessions(
            token TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id),
            created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS user_funds(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id),
            fund_code TEXT NOT NULL,
            fund_name TEXT NOT NULL,
            sort_order INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            UNIQUE(user_id, fund_code));
        CREATE INDEX IF NOT EXISTS idx_user_funds_user ON user_funds(user_id);
        CREATE TABLE IF NOT EXISTS holdings_cache(
            fund_code TEXT PRIMARY KEY,
            holdings_json TEXT NOT NULL,
            report_label TEXT,
            report_date TEXT,
            source TEXT,
            fetched_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS fund_market_map_cache(
            fund_code TEXT PRIMARY KEY,
            map_json TEXT NOT NULL,
            fetched_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS overseas_fund_map(
            fund_code TEXT PRIMARY KEY,
            hkfcode TEXT NOT NULL,
            last_checked_at REAL,
            last_status TEXT,
            fetched_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS overseas_stock_map(
            name_key TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            code TEXT NOT NULL,
            market TEXT NOT NULL,
            source TEXT NOT NULL,
            confirmed INTEGER NOT NULL DEFAULT 0,
            fetched_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS nav_cache(
            fund_code TEXT PRIMARY KEY,
            nav_date TEXT,
            dwjz REAL,
            jzzzl REAL,
            prev_nav_date TEXT,
            prev_dwjz REAL,
            prev_jzzzl REAL,
            fetched_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS rank_cache(
            key TEXT PRIMARY KEY,
            payload TEXT NOT NULL,
            fetched_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS est_history(
            fund_code TEXT NOT NULL,
            ts INTEGER NOT NULL,
            est_change_pct REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_est_history ON est_history(fund_code, ts);
        CREATE TABLE IF NOT EXISTS fund_minute_points(
            fund_code TEXT NOT NULL,
            ts INTEGER NOT NULL,
            est_pct REAL NOT NULL,
            PRIMARY KEY(fund_code, ts));
        CREATE INDEX IF NOT EXISTS idx_fund_minute_points_ts
            ON fund_minute_points(ts);
        CREATE TABLE IF NOT EXISTS stock_trends_cache(
            secid TEXT NOT NULL,
            date TEXT NOT NULL,
            payload TEXT NOT NULL,
            fetched_at REAL NOT NULL,
            PRIMARY KEY(secid, date));
        CREATE INDEX IF NOT EXISTS idx_stock_trends_cache_date
            ON stock_trends_cache(date);
        CREATE TABLE IF NOT EXISTS fund_index_map(
            fund_code TEXT PRIMARY KEY,
            index_name TEXT,
            secid TEXT,
            fetched_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS em_secid_map(
            code TEXT PRIMARY KEY,
            name TEXT,
            secid TEXT,
            fetched_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS stock_industry(
            code TEXT PRIMARY KEY,
            industry TEXT,
            fetched_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS fund_type_cache(
            fund_code TEXT PRIMARY KEY,
            ftype TEXT,
            fetched_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS mrf_symbol_map(
            fund_code TEXT PRIMARY KEY,
            isin TEXT,
            yahoo_symbol TEXT,
            resolved_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS fund_stock_position(
            fund_code TEXT PRIMARY KEY,
            stock_pct REAL,
            fetched_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS fund_beta(
            fund_code TEXT PRIMARY KEY,
            alpha REAL,
            beta REAL,
            n INTEGER NOT NULL DEFAULT 0,
            mae_raw REAL,
            mae_cal REAL,
            updated_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS fund_benchmark(
            fund_code TEXT PRIMARY KEY,
            benchmark TEXT,
            fund_name TEXT,
            fetched_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS fund_bond_beta(
            fund_code TEXT PRIMARY KEY,
            alpha REAL,
            beta REAL,
            n INTEGER NOT NULL DEFAULT 0,
            mae_raw REAL,
            mae_cal REAL,
            proxy_code TEXT,
            updated_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS fund_holders(
            fund_code TEXT PRIMARY KEY,
            holder_count INTEGER,
            report_date TEXT,
            updated_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS fund_nav_history(
            fund_code TEXT NOT NULL,
            date TEXT NOT NULL,
            nav REAL NOT NULL,
            change_pct REAL,
            fetched_at REAL NOT NULL,
            PRIMARY KEY(fund_code, date));
        CREATE TABLE IF NOT EXISTS stock_daily_cache(
            secid TEXT NOT NULL,
            date TEXT NOT NULL,
            close REAL NOT NULL,
            fetched_at REAL NOT NULL,
            PRIMARY KEY(secid, date));
        CREATE TABLE IF NOT EXISTS market_cn_turnover(
            date TEXT PRIMARY KEY,
            amount_yi REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS market_cn_forecasts(
            date TEXT PRIMARY KEY,
            lo REAL NOT NULL,
            hi REAL NOT NULL,
            issued_on TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS market_us_series(
            date TEXT PRIMARY KEY,
            vxn REAL NOT NULL,
            ndx REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS prewarm_queue(
            fund_code TEXT PRIMARY KEY,
            status TEXT NOT NULL DEFAULT 'pending',
            priority INTEGER NOT NULL DEFAULT 0,
            attempts INTEGER NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS system_errors(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            source TEXT NOT NULL,
            message TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_system_errors_ts ON system_errors(ts);
        """
    )
    # Migration: user_funds.category (added 2026-11-19)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(user_funds)").fetchall()]
    if "category" not in cols:
        conn.execute("ALTER TABLE user_funds ADD COLUMN category TEXT NOT NULL DEFAULT ''")
    # Migration: holdings_cache.source (added 2026-12-01, TrueNAV 1.2 QDII
    # 适配) — which source produced the cached holdings (jjcc/fuyao/
    # overseas); NULL for rows cached before this column existed.
    hcols = [r[1] for r in conn.execute("PRAGMA table_info(holdings_cache)").fetchall()]
    if "source" not in hcols:
        conn.execute("ALTER TABLE holdings_cache ADD COLUMN source TEXT")
    # Migration: fund_nav_history.div (added 2026-12-03, 复权净值口径) —
    # per-share dividend paid on that NAV date (eastmoney lsjz FHFCZ);
    # NULL for rows cached before this column existed (treated as stale
    # and refetched, never as 0).
    nhcols = [r[1] for r in conn.execute("PRAGMA table_info(fund_nav_history)").fetchall()]
    if "div" not in nhcols:
        conn.execute("ALTER TABLE fund_nav_history ADD COLUMN div REAL")
    # Seed the overseas-archive pilot maps (human-verified 2026-12-01
    # against the 2026-09-30 top-10 + known listings). INSERT OR IGNORE:
    # a hand-corrected row is never overwritten by the seed.
    for _fc, _hk in OVERSEAS_HKFCODE_SEED.items():
        conn.execute(
            "INSERT OR IGNORE INTO overseas_fund_map"
            "(fund_code, hkfcode, last_checked_at, last_status, fetched_at) "
            "VALUES(?,?,NULL,NULL,?)", (_fc, _hk, time.time()))
    for _nk, (_cd, _mk) in OVERSEAS_STOCK_SEED.items():
        conn.execute(
            "INSERT OR IGNORE INTO overseas_stock_map"
            "(name_key, name, code, market, source, confirmed, fetched_at) "
            "VALUES(?,?,?,?,'seed',1,?)",
            (_nk, _nk, _cd, _mk, time.time()))
    # Migration: users.refresh_seconds (added 2026-11-20)
    ucols = [r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
    if "refresh_seconds" not in ucols:
        conn.execute("ALTER TABLE users ADD COLUMN refresh_seconds INTEGER NOT NULL DEFAULT 60")
    # Migration: users.is_admin (added 2026-11-20, v1.2.0)
    if "is_admin" not in ucols:
        conn.execute("ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0")
    # Migration: users.is_disabled (added 2026-11-30, v2.1.0, admin redesign)
    # Disabled users keep all history/data and cannot log in; prefer this
    # over deleting a user.
    if "is_disabled" not in ucols:
        conn.execute("ALTER TABLE users ADD COLUMN is_disabled INTEGER NOT NULL DEFAULT 0")
    # Admin ops log (added 2026-11-30, v2.1.0, admin redesign): key admin
    # actions (backup/restore/notice/user/password/upload) for audit.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS admin_ops_log("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, admin_id INTEGER, "
        "admin_username TEXT, action TEXT NOT NULL, target_type TEXT, "
        "target_id TEXT, detail TEXT, created_at TEXT NOT NULL)")
    # Migration: users.email (added 2026-11-23, v1.4.0) — nullable for
    # legacy users; unique via index (SQLite ADD COLUMN cannot take UNIQUE;
    # a unique index still allows multiple NULLs).
    if "email" not in ucols:
        conn.execute("ALTER TABLE users ADD COLUMN email TEXT")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email ON users(email)")
    # Migration: online tracking (added 2026-11-23, v1.4.0) — session
    # heartbeat timestamp + accumulated online seconds per user, plus an
    # IP geolocation cache (province/city via ip-api.com, fetched once).
    if "total_online_seconds" not in ucols:
        conn.execute("ALTER TABLE users ADD COLUMN total_online_seconds INTEGER NOT NULL DEFAULT 0")
    scols = [r[1] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()]
    if "last_seen_at" not in scols:
        conn.execute("ALTER TABLE sessions ADD COLUMN last_seen_at TEXT")
    # Migration: login/activity stats split (2026-12-22) — a session can
    # live for weeks, so "last login" (password login, login_log) and
    # "last active" (heartbeat) are different facts. sessions.last_ip is
    # the IP of the session's latest authenticated request;
    # users.last_active_at is the user-level heartbeat clock used to
    # dedupe online-time accumulation across parallel sessions.
    if "last_ip" not in scols:
        conn.execute("ALTER TABLE sessions ADD COLUMN last_ip TEXT")
    if "last_active_at" not in ucols:
        conn.execute("ALTER TABLE users ADD COLUMN last_active_at TEXT")
    # Seed the user-level clock from existing session heartbeats (the
    # best historical last-activity we have). Only fills NULLs; the
    # accumulated total_online_seconds stock is never rewritten.
    conn.execute(
        "UPDATE users SET last_active_at=("
        "SELECT MAX(last_seen_at) FROM sessions "
        "WHERE sessions.user_id=users.id) "
        "WHERE last_active_at IS NULL AND EXISTS ("
        "SELECT 1 FROM sessions WHERE sessions.user_id=users.id "
        "AND last_seen_at IS NOT NULL)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS ip_geo("
        "ip TEXT PRIMARY KEY, country TEXT, region TEXT, city TEXT, "
        "fetched_at REAL NOT NULL)"
    )
    # Email verification codes (v1.4.0): one active code per (email,
    # purpose); codes stored hashed. email_code_log backs the daily cap.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS email_codes("
        "email TEXT NOT NULL, purpose TEXT NOT NULL, code_hash TEXT NOT NULL, "
        "expires_at REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, "
        "created_at REAL NOT NULL, PRIMARY KEY(email, purpose))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS email_code_log("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT NOT NULL, "
        "purpose TEXT NOT NULL, sent_at REAL NOT NULL)"
    )
    # 宽基资金 etf-flow (decision layer, 2026-12-12): raw daily shares/NAV
    # for the fixed 20-ETF basket, CSI300 closes, rebuilt daily aggregates
    # (net flow / F5 / percentile / A′-D state), and the 5-min cumulative
    # turnover baseline for the same-progress multiple. See the etf-flow
    # section below for sources and schedule.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS etf_flow_daily("
        "date TEXT NOT NULL, code TEXT NOT NULL, shares REAL, nav REAL, "
        "name TEXT, PRIMARY KEY(date, code))")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS etf_flow_index("
        "date TEXT PRIMARY KEY, hs300_close REAL NOT NULL)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS etf_flow_agg("
        "date TEXT PRIMARY KEY, coverage INTEGER NOT NULL, "
        "complete INTEGER NOT NULL, net_flow REAL, top_code TEXT, "
        "top_name TEXT, top_flow REAL, aum REAL, f5 REAL, f5_pct REAL, "
        "hs300_5d REAL, hs300_20d REAL, state TEXT, tail_ratio REAL, "
        "day_amount REAL, updated_at REAL NOT NULL)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS etf_flow_minute("
        "date TEXT NOT NULL, bucket TEXT NOT NULL, cum_amount REAL NOT NULL, "
        "PRIMARY KEY(date, bucket))")
    # Login log table (added 2026-11-20, v1.2.0)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS login_log("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL, "
        "user_id INTEGER, success INTEGER NOT NULL, ip TEXT, "
        "user_agent TEXT, created_at TEXT NOT NULL)"
    )
    # Admin notice (added 2026-11-26): single latest message, shown under
    # the page title; publishing overwrites the previous one.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS admin_notice("
        "id INTEGER PRIMARY KEY CHECK(id=1), message TEXT NOT NULL, "
        "created_at REAL NOT NULL)"
    )
    # Promote the configured admin account (idempotent; no-op until it registers)
    admin_name = os.environ.get("ADMIN_USERNAME", "allen314").strip()
    if admin_name:
        conn.execute("UPDATE users SET is_admin=1 WHERE username=?", (admin_name,))
    # Migration: nav_cache prev-day NAV columns (added 2026-11-20)
    ncols = [r[1] for r in conn.execute("PRAGMA table_info(nav_cache)").fetchall()]
    for col, ddl in (("prev_nav_date", "TEXT"), ("prev_dwjz", "REAL"), ("prev_jzzzl", "REAL")):
        if col not in ncols:
            conn.execute(f"ALTER TABLE nav_cache ADD COLUMN {col} {ddl}")
    # Migration: mrf_symbol_map.isin (added 2026-11-23, v1.4.0)
    mcols = [r[1] for r in conn.execute("PRAGMA table_info(mrf_symbol_map)").fetchall()]
    if mcols and "isin" not in mcols:
        conn.execute("ALTER TABLE mrf_symbol_map ADD COLUMN isin TEXT")
    # Category ordering table + backfill from existing fund categories (idempotent)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS user_categories("
        "user_id INTEGER NOT NULL, name TEXT NOT NULL, "
        "sort_order INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(user_id, name))"
    )
    cat_rows = conn.execute(
        "SELECT user_id, category, MIN(sort_order) AS m FROM user_funds "
        "WHERE category <> '' GROUP BY user_id, category ORDER BY user_id, m, category"
    ).fetchall()
    for c_uid, c_name, _m in cat_rows:
        nxt = conn.execute(
            "SELECT COALESCE(MAX(sort_order),-1)+1 FROM user_categories WHERE user_id=?", (c_uid,)
        ).fetchone()[0]
        conn.execute(
            "INSERT OR IGNORE INTO user_categories(user_id, name, sort_order) VALUES(?,?,?)",
            (c_uid, c_name, nxt),
        )
    # Holdings (Phase 1, 2026-11-30; entry model reworked 2026-12-01):
    # one row per trade. shares / cost_amount stored as Decimal
    # strings, never SQLite floats. No fund name / category / NAV /
    # note columns: name comes from user_funds, category from the
    # watchlist relation when the fund is watched (else 未分组), NAV /
    # market value / profit are computed from cached data, note was
    # dropped 2026-12-01 (unused). Entry converts amount/profit/days
    # into shares/cost/buy_date at write time (see _holding_convert).
    conn.execute(
        "CREATE TABLE IF NOT EXISTS user_holdings("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, "
        "fund_code TEXT NOT NULL, buy_date TEXT NOT NULL, "
        "shares TEXT NOT NULL, cost_amount TEXT NOT NULL, "
        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_holdings_user_fund "
                 "ON user_holdings(user_id, fund_code)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_holdings_user_date "
                 "ON user_holdings(user_id, buy_date)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_holdings_user_id "
                 "ON user_holdings(user_id, id)")
    # Migration: pending shares (added 2026-12-01) — a holding entered
    # without a confirmed NAV has no shares yet: shares stays "0" (the
    # column is NOT NULL), shares_pending=1 marks it, pending_amount
    # keeps the user-entered holding amount so shares can be backfilled
    # as amount / NAV once an official NAV lands. Purely additive:
    # existing rows default to shares_pending=0, pending_amount NULL,
    # and keep their meaning.
    hcols = [r[1] for r in conn.execute("PRAGMA table_info(user_holdings)").fetchall()]
    if "shares_pending" not in hcols:
        conn.execute("ALTER TABLE user_holdings ADD COLUMN shares_pending INTEGER NOT NULL DEFAULT 0")
    if "pending_amount" not in hcols:
        conn.execute("ALTER TABLE user_holdings ADD COLUMN pending_amount TEXT")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS user_holding_prefs("
        "user_id INTEGER NOT NULL, fund_code TEXT NOT NULL, "
        "dividend_mode TEXT NOT NULL DEFAULT 'reinvest', "
        "updated_at TEXT NOT NULL)")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_holding_prefs_user_fund "
                 "ON user_holding_prefs(user_id, fund_code)")
    # Holdings categories (split from watchlist categories 2026-12-01):
    # a separate namespace, one list per user, same shape as
    # user_categories. A holding fund's category lives on its prefs
    # row (same (user, fund) grain as dividend_mode).
    conn.execute(
        "CREATE TABLE IF NOT EXISTS user_holding_categories("
        "user_id INTEGER NOT NULL, name TEXT NOT NULL, "
        "sort_order INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(user_id, name))")
    hpcols = [r[1] for r in conn.execute("PRAGMA table_info(user_holding_prefs)").fetchall()]
    if "category" not in hpcols:
        conn.execute("ALTER TABLE user_holding_prefs ADD COLUMN category TEXT NOT NULL DEFAULT ''")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS user_holding_cat_migrated("
        "user_id INTEGER PRIMARY KEY, migrated_at TEXT NOT NULL)")
    # Feedback tickets (2026-12-01): id is the ticket number;
    # screenshot lives on disk under FEEDBACK_DIR, only its
    # relative path is stored here. No email in this flow.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS feedback_tickets("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, "
        "description TEXT NOT NULL, screenshot_path TEXT, "
        "page TEXT NOT NULL DEFAULT '', app_version TEXT NOT NULL DEFAULT '', "
        "user_agent TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending', "
        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_feedback_user "
                 "ON feedback_tickets(user_id, id)")
    # Feature dots (2026-12-03): per-user "seen" state for new-feature
    # red dots. A missing row means unseen: every user sees the dot
    # until they open the feature once. Add a new feature by adding its
    # key to _FEATURE_KEYS below.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS feature_seen("
        "user_id INTEGER NOT NULL, feature_key TEXT NOT NULL, "
        "seen_at TEXT NOT NULL, PRIMARY KEY(user_id, feature_key))")
    # 大A晴雨表（2026-12-12）：日度读数/72h源缓存/论坛映射/元数据，
    # DDL 与 barometer.store 共用一份。
    for _stmt in _barometer_store.DDL:
        conn.execute(_stmt)
    # 细主题板块（2026-12-16）：sector_theme/stock_theme/fund_theme/
    # user_sector_watch + 种子与人工钉选同步（见细主题板块一节）。
    _ensure_sector_tables(conn)
    # 上游接口统一管理：静默状态表 + 载入（push2 系静默期跨重启保留）。
    conn.execute(
        "CREATE TABLE IF NOT EXISTS upstream_state("
        "key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    _sil_row = conn.execute(
        "SELECT value FROM upstream_state WHERE key='silence'").fetchone()
    if _sil_row:
        try:
            _upstream_manager.import_silence_state(json.loads(_sil_row[0]))
        except Exception:
            pass
    conn.commit()
    conn.close()


_db_local = threading.local()


def _db_conn():
    """Thread-local reused connection (2026-12-24 hotspot fix):
    opening a fresh connection + commit-fsync per call was ~15% of
    sampled wall time. No await happens inside a db() block, so a
    thread-local connection is never shared across interleaved
    tasks; nested db() calls (helpers invoked inside a block) share
    it via the depth counter and only the outermost commits.
    WAL + synchronous=NORMAL: commits no longer fsync per call
    (a power loss can drop the last transactions, never corrupt)."""
    path = str(DB_PATH)
    conn = getattr(_db_local, "conn", None)
    if conn is not None and getattr(_db_local, "path", None) != path:
        try:
            conn.close()
        except Exception:
            pass
        conn = None
    if conn is None:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA cache_size=-8000")
        conn.execute("PRAGMA temp_store=MEMORY")
        _db_local.conn = conn
        _db_local.path = path
        _db_local.depth = 0
    return conn


@contextmanager
def db():
    conn = _db_conn()
    _db_local.depth = getattr(_db_local, "depth", 0) + 1
    try:
        yield conn
    except BaseException:
        _db_local.depth -= 1
        if _db_local.depth == 0 and conn.in_transaction:
            conn.rollback()
        raise
    _db_local.depth -= 1
    if _db_local.depth == 0 and conn.in_transaction:
        conn.commit()


# Bounded TTL memo for the *_cached DB-row readers (2026-12-24):
# they were re-opening SQLite per fund per estimate round (~14% of
# sampled wall time). 60s TTL, FIFO-capped, keyed by DB path so
# tests swapping DB_PATH never see another DB's rows; writers
# invalidate their kind explicitly (see _memo_invalidate calls).
_ROW_MEMO_TTL = 60.0
_ROW_MEMO_CAP = 4096
_row_memo: dict = {}
_row_memo_lock = threading.Lock()
_MISS = object()


def _memo_get(kind, code):
    key = (str(DB_PATH), kind, code)
    with _row_memo_lock:
        hit = _row_memo.get(key)
        if hit is not None and time.time() - hit[1] < _ROW_MEMO_TTL:
            return hit[0]
        if hit is not None:
            _row_memo.pop(key, None)
    return _MISS


def _memo_put(kind, code, value):
    key = (str(DB_PATH), kind, code)
    with _row_memo_lock:
        _row_memo.pop(key, None)
        _row_memo[key] = (value, time.time())
        while len(_row_memo) > _ROW_MEMO_CAP:
            _row_memo.pop(next(iter(_row_memo)), None)
    return value


def _memo_invalidate(kind, code):
    with _row_memo_lock:
        _row_memo.pop((str(DB_PATH), kind, code), None)


def _trim_cache(cache: dict, cap: int):
    """FIFO-trim a plain dict cache to cap entries (insertion order)."""
    while len(cache) > cap:
        cache.pop(next(iter(cache)), None)


def _cache_put(cache: dict, key, value, cap: int):
    cache.pop(key, None)
    cache[key] = value
    _trim_cache(cache, cap)


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def _iso(ts):
    """Epoch seconds -> UTC ISO string (None-safe)."""
    if not ts:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


# ------------------------------------------------- system status (v1.4.3)
# In-memory background-worker status for the admin 系统状态 page. Each
# loop records last_run / last_result / next_run (epoch seconds) here;
# the page combines this with DB-derived stats.
_worker_status: dict = {}


def _wstat(name: str, **kw):
    st = _worker_status.setdefault(name, {})
    st.update(kw)
    return st


_ERR_DEDUPE_SEC = 600   # same source+message recorded at most once per 10 min
_ERR_KEEP_SEC = 7 * 86400


def log_error(source: str, message: str):
    """Record a system error for the admin 系统状态 page (v1.4.3).
    Dedupes identical source+message within 10 minutes so an upstream
    outage can't flood the table; prunes rows older than 7 days.
    Never raises — error logging must not break the caller."""
    try:
        msg = str(message)[:500]
        now = time.time()
        with db() as conn:
            last = conn.execute(
                "SELECT MAX(ts) AS t FROM system_errors WHERE source=? AND message=?",
                (source, msg)).fetchone()
            if last and last["t"] and now - last["t"] < _ERR_DEDUPE_SEC:
                return
            conn.execute(
                "INSERT INTO system_errors(ts, source, message) VALUES(?,?,?)",
                (now, source, msg))
            conn.execute("DELETE FROM system_errors WHERE ts < ?",
                         (now - _ERR_KEEP_SEC,))
    except Exception:
        pass


# ---------------------------------------------------------------- auth
def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200_000)
    return f"{salt}${dk.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        salt, hexdk = stored.split("$", 1)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200_000)
        return hmac.compare_digest(dk.hex(), hexdk)
    except Exception:
        return False


def _parse_iso(ts):
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except Exception:
        return None
    # Legacy rows may carry naive timestamps; everything we write is
    # UTC, so read naive as UTC instead of crashing on aware-naive math.
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _latest_iso(*values):
    """Latest parseable ISO timestamp among values (original string)."""
    best, best_dt = None, None
    for v in values:
        dt = _parse_iso(v)
        if dt is not None and (best_dt is None or dt > best_dt):
            best, best_dt = v, dt
    return best


HEARTBEAT_MIN_INTERVAL_SECONDS = 60   # per-session write throttle
ONLINE_CREDIT_CAP_SECONDS = 600       # max online credit per heartbeat gap

# Client IP of the request being served, stashed by _ClientIpMiddleware
# so current_user_id() can stamp the session's last_ip without threading
# a Request through every endpoint. None outside an HTTP request.
_request_client_ip = contextvars.ContextVar("request_client_ip", default=None)


def _valid_ip(value) -> str:
    value = (value or "").strip()
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return ""


def _client_ip_from_headers(headers, peer: str = "") -> str:
    """Real client IP behind our proxies.

    CF-Connecting-IP (set by the Cloudflare edge) first, then X-Real-IP
    (nginx sets it to $remote_addr), then the TCP peer. X-Forwarded-For
    is deliberately NOT trusted: its first entry is client-supplied and
    trivially spoofed, which is how stale/forged IPs got into the admin
    page. Header values that are not valid IPs are ignored.
    """
    for name in ("cf-connecting-ip", "x-real-ip"):
        ip = _valid_ip(headers.get(name, ""))
        if ip:
            return ip
    return _valid_ip(peer) or (peer or "").strip()


def _client_ip(request: Request) -> str:
    return _client_ip_from_headers(
        request.headers,
        request.client.host if request.client else "")


class _ClientIpMiddleware:
    """Pure-ASGI middleware: record the client IP in a contextvar for
    the duration of the request (sync endpoints run in a threadpool
    that copies the context). No body/response buffering."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in scope.get("headers", [])}
        client = scope.get("client") or ("",)
        token = _request_client_ip.set(_client_ip_from_headers(
            headers, client[0] if client else ""))
        try:
            await self.app(scope, receive, send)
        finally:
            _request_client_ip.reset(token)


app.add_middleware(_ClientIpMiddleware)


def _heartbeat(conn, token: str, user_id: int, last_seen_at,
               last_ip=None, client_ip=None, now=None):
    """Session heartbeat + user-level online-time accumulation.

    Online-time口径 (2026-12-22): credit is computed once per USER from
    users.last_active_at, never per session, so parallel sessions
    (phone + desktop) cannot double-count the same wall-clock minutes.
    A gap is credited in full up to ONLINE_CREDIT_CAP_SECONDS (600s,
    the old continuity threshold / max auto-refresh interval); a longer
    gap — background suspension, returning days later — credits only
    that 600s tail instead of the old all-or-nothing (<=600 full,
    >600 zero). The error per break is therefore bounded at 600s and
    the rule is monotonic (no cliff at 601s). The first heartbeat ever
    (no prior last_active_at) credits 0. Historical
    total_online_seconds accumulated under the old口径 is left as-is.

    Writes are throttled to one per HEARTBEAT_MIN_INTERVAL_SECONDS per
    session, except that an IP change always writes immediately so
    sessions.last_ip tracks the current exit IP. The user-level claim
    is a compare-and-swap on last_active_at: if a parallel session
    already claimed this interval, this heartbeat credits nothing.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    ip_changed = bool(client_ip) and client_ip != last_ip
    last = _parse_iso(last_seen_at)
    if (last is not None and not ip_changed
            and (now - last).total_seconds() < HEARTBEAT_MIN_INTERVAL_SECONDS):
        return
    row = conn.execute(
        "SELECT last_active_at FROM users WHERE id=?", (user_id,)).fetchone()
    if row is not None:
        prev_raw = row[0]
        prev = _parse_iso(prev_raw)
        credit = 0
        if prev is not None:
            delta = (now - prev).total_seconds()
            if delta > 0:
                credit = int(min(delta, ONLINE_CREDIT_CAP_SECONDS))
        if prev_raw is None:
            conn.execute(
                "UPDATE users SET last_active_at=?, "
                "total_online_seconds = total_online_seconds + ? "
                "WHERE id=? AND last_active_at IS NULL",
                (now.isoformat(), credit, user_id))
        else:
            conn.execute(
                "UPDATE users SET last_active_at=?, "
                "total_online_seconds = total_online_seconds + ? "
                "WHERE id=? AND last_active_at=?",
                (now.isoformat(), credit, user_id, prev_raw))
    conn.execute(
        "UPDATE sessions SET last_seen_at=?, "
        "last_ip=COALESCE(NULLIF(?, ''), last_ip) WHERE token=?",
        (now.isoformat(), client_ip or "", token))


def current_user_id(session: Optional[str]) -> int:
    if not session:
        raise HTTPException(401, "未登录")
    with db() as conn:
        row = conn.execute(
            "SELECT user_id, last_seen_at, last_ip FROM sessions WHERE token=?",
            (session,)
        ).fetchone()
        if not row:
            raise HTTPException(401, "会话已失效，请重新登录")
        _heartbeat(conn, session, row["user_id"], row["last_seen_at"],
                   last_ip=row["last_ip"],
                   client_ip=_request_client_ip.get())
    return row["user_id"]


def require_admin(session: Optional[str]) -> int:
    uid = current_user_id(session)  # 401 when unauthenticated
    with db() as conn:
        row = conn.execute("SELECT is_admin FROM users WHERE id=?", (uid,)).fetchone()
    if not row or not row["is_admin"]:
        raise HTTPException(403, "需要管理员权限")
    return uid


def _log_login(conn, username: str, user_id, success: bool, request: Request):
    conn.execute(
        "INSERT INTO login_log(username, user_id, success, ip, user_agent, created_at) VALUES(?,?,?,?,?,?)",
        (username, user_id, 1 if success else 0, _client_ip(request),
         request.headers.get("user-agent", "")[:200], now_iso()),
    )


# --- email verification codes (v1.4.0) ---
def _require_email_auth():
    if not EMAIL_AUTH:
        raise HTTPException(404, "功能未启用")


def _norm_email(email: str) -> str:
    email = (email or "").strip().lower()
    if not EMAIL_RE.match(email):
        raise HTTPException(400, "邮箱格式不正确")
    return email


def _code_hash(email: str, purpose: str, code: str) -> str:
    return hashlib.sha256(f"{email}:{purpose}:{code}".encode()).hexdigest()


def _send_code_mail(email: str, purpose: str, code: str):
    """Send the code by SMTP, or log it when SMTP is not configured.

    Codes are never logged when real SMTP is configured.
    """
    if not SMTP_HOST:
        logger.warning("[email-code] to=%s purpose=%s code=%s", email, purpose, code)
        return
    msg = EmailMessage()
    msg["Subject"] = "【基金自算估值】验证码"
    msg["From"] = SMTP_FROM
    msg["To"] = email
    msg.set_content(
        f"您的验证码是：{code}\n\n"
        "验证码 10 分钟内有效，请勿泄露给他人。\n"
        "如非本人操作，请忽略本邮件。"
    )
    if SMTP_SSL:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=15) as s:
            if SMTP_USER:
                s.login(SMTP_USER, SMTP_PASS)
            s.send_message(msg)
    else:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as s:
            s.starttls()
            if SMTP_USER:
                s.login(SMTP_USER, SMTP_PASS)
            s.send_message(msg)


def _issue_code(conn, email: str, purpose: str):
    """Rate-limit, generate, store and send a fresh code (replaces old)."""
    now = time.time()
    row = conn.execute(
        "SELECT created_at FROM email_codes WHERE email=? AND purpose=?", (email, purpose)
    ).fetchone()
    if row and now - row["created_at"] < EMAIL_CODE_COOLDOWN:
        retry = int(EMAIL_CODE_COOLDOWN - (now - row["created_at"])) + 1
        raise HTTPException(429, f"发送太频繁，请 {retry} 秒后再试")
    day_start = datetime.now(ZoneInfo("Asia/Shanghai")).replace(
        hour=0, minute=0, second=0, microsecond=0).timestamp()
    sent_today = conn.execute(
        "SELECT COUNT(*) AS n FROM email_code_log WHERE email=? AND sent_at>=?",
        (email, day_start),
    ).fetchone()["n"]
    if sent_today >= EMAIL_CODE_DAILY_MAX:
        raise HTTPException(429, "今日验证码发送次数已达上限，请明天再试")
    code = f"{secrets.randbelow(1_000_000):06d}"
    conn.execute(
        "INSERT INTO email_codes(email, purpose, code_hash, expires_at, attempts, created_at) "
        "VALUES(?,?,?,?,0,?) ON CONFLICT(email, purpose) DO UPDATE SET "
        "code_hash=excluded.code_hash, expires_at=excluded.expires_at, "
        "attempts=0, created_at=excluded.created_at",
        (email, purpose, _code_hash(email, purpose, code), now + EMAIL_CODE_TTL, now),
    )
    conn.execute(
        "INSERT INTO email_code_log(email, purpose, sent_at) VALUES(?,?,?)",
        (email, purpose, now),
    )
    conn.commit()
    try:
        _send_code_mail(email, purpose, code)
    except Exception:
        logger.exception("email code send failed")
        # Roll back the issued code so the user can retry immediately.
        conn.execute("DELETE FROM email_codes WHERE email=? AND purpose=?", (email, purpose))
        conn.execute(
            "DELETE FROM email_code_log WHERE id=(SELECT MAX(id) FROM email_code_log WHERE email=?)",
            (email,),
        )
        conn.commit()
        raise HTTPException(502, "邮件发送失败，请稍后重试")


def _verify_code(conn, email: str, purpose: str, code: str):
    """Verify a code; raises HTTPException on any failure.

    Wrong attempts are committed immediately (the db() context would roll
    back on raise). Success consumes (deletes) the code.
    """
    code = (code or "").strip()
    row = conn.execute(
        "SELECT code_hash, expires_at, attempts FROM email_codes WHERE email=? AND purpose=?",
        (email, purpose),
    ).fetchone()
    if not row:
        raise HTTPException(400, "验证码不存在或已失效，请重新获取")
    if time.time() > row["expires_at"]:
        conn.execute("DELETE FROM email_codes WHERE email=? AND purpose=?", (email, purpose))
        conn.commit()
        raise HTTPException(400, "验证码已过期，请重新获取")
    if row["attempts"] >= EMAIL_CODE_MAX_ATTEMPTS:
        conn.execute("DELETE FROM email_codes WHERE email=? AND purpose=?", (email, purpose))
        conn.commit()
        raise HTTPException(400, "验证码错误次数过多，请重新获取")
    if not hmac.compare_digest(_code_hash(email, purpose, code), row["code_hash"]):
        attempts = row["attempts"] + 1
        if attempts >= EMAIL_CODE_MAX_ATTEMPTS:
            conn.execute("DELETE FROM email_codes WHERE email=? AND purpose=?", (email, purpose))
        else:
            conn.execute(
                "UPDATE email_codes SET attempts=? WHERE email=? AND purpose=?",
                (attempts, email, purpose),
            )
        conn.commit()
        raise HTTPException(400, "验证码不正确")
    conn.execute("DELETE FROM email_codes WHERE email=? AND purpose=?", (email, purpose))
    conn.commit()


class AuthBody(BaseModel):
    username: str
    password: str


class AddFundBody(BaseModel):
    fund_code: str
    category: str = ""
    fund_name: str = ""  # from the frontend's search result; resolved in
    # the background when omitted so the mutation never waits on upstream


class AddHoldingBody(BaseModel):
    fund_code: str
    market_value: str  # Decimal string, > 0, 当前市值（持有金额）
    profit: str  # Decimal string, 浮动盈亏（可负）
    holding_days: str  # 持有天数，整数天，>= 0（parsed, not Pydantic int,
    # so a bad value is a 400 like every other holdings input)
    dividend_mode: str = "reinvest"  # 'cash' | 'reinvest'
    overwrite: bool = False  # True: delete this fund's existing records
    # (if any) in the same transaction and store the new opening entry;
    # False keeps the v1 one-record-per-fund rule (duplicate is a 400).


class UpdateHoldingBody(BaseModel):
    fund_code: Optional[str] = None  # rejected when present: immutable
    user_id: Optional[str] = None  # rejected when present: immutable
    market_value: Optional[str] = None
    profit: Optional[str] = None
    holding_days: Optional[str] = None


class DividendModeBody(BaseModel):
    dividend_mode: str  # 'cash' | 'reinvest'


class ReorderBody(BaseModel):
    ids: list
    category: str = ""


class CategoryReorderBody(BaseModel):
    names: list


class CategoryBody(BaseModel):
    category: str


class SettingsBody(BaseModel):
    refresh_seconds: int


class CategoryCreateBody(BaseModel):
    name: str


class CategoryRenameBody(BaseModel):
    old: str
    new: str


class CategoryDeleteBody(BaseModel):
    name: str


class ChangePasswordBody(BaseModel):
    old_password: str
    new_password: str


class SendCodeBody(BaseModel):
    email: str
    purpose: str  # register | reset | bind


class RegisterBody(BaseModel):
    username: str
    password: str
    # Optional so username+password registration works when EMAIL_AUTH is
    # off; when EMAIL_AUTH=1 both are required and verified in register().
    email: str = ""
    code: str = ""


class ResetPasswordBody(BaseModel):
    email: str
    code: str
    new_password: str


class BindEmailBody(BaseModel):
    email: str
    code: str


class ChangeUsernameBody(BaseModel):
    username: str


@app.get("/api/config")
def public_config():
    # Unauthenticated bootstrap config for the frontend (the register form
    # is shown before login, so /api/me alone cannot carry this flag).
    return {"email_auth": EMAIL_AUTH, "version": APP_VERSION,
            "data_flow_ok": _data_flow_ok()}


@app.post("/api/email/send-code")
def send_email_code(body: SendCodeBody, session: Optional[str] = Cookie(default=None)):
    _require_email_auth()
    email = _norm_email(body.email)
    purpose = (body.purpose or "").strip()
    if purpose not in ("register", "reset", "bind"):
        raise HTTPException(400, "purpose 不正确")
    with db() as conn:
        owner = conn.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
        if purpose == "register":
            if owner:
                raise HTTPException(409, "该邮箱已注册")
        elif purpose == "reset":
            if not owner:
                # Same response as a real send — don't reveal existence.
                return {"ok": True}
        elif purpose == "bind":
            uid = current_user_id(session)
            me_row = conn.execute("SELECT email FROM users WHERE id=?", (uid,)).fetchone()
            if me_row and me_row["email"]:
                raise HTTPException(400, "已绑定邮箱，如需更换请联系管理员")
            if owner and owner["id"] != uid:
                raise HTTPException(409, "该邮箱已被其他账号使用")
        _issue_code(conn, email, purpose)
    return {"ok": True}


@app.post("/api/register")
def register(body: RegisterBody, response: Response, request: Request):
    username = body.username.strip()
    if len(username) < 3 or len(username) > 32:
        raise HTTPException(400, "用户名需 3-32 个字符")
    if len(body.password) < 6:
        raise HTTPException(400, "密码至少 6 位")
    # EMAIL_AUTH off (default): plain username+password registration; any
    # email/code in the body is ignored. On: v1.4.0 verified-email flow.
    email = _norm_email(body.email) if EMAIL_AUTH else None
    with db() as conn:
        if EMAIL_AUTH:
            _verify_code(conn, email, "register", body.code)
        try:
            cur = conn.execute(
                "INSERT INTO users(username, password_hash, created_at, email) VALUES(?,?,?,?)",
                (username, hash_password(body.password), now_iso(), email),
            )
        except sqlite3.IntegrityError:
            raise HTTPException(409, "用户名或邮箱已存在" if EMAIL_AUTH else "用户名已存在")
        user_id = cur.lastrowid
        token = secrets.token_urlsafe(32)
        conn.execute(
            "INSERT INTO sessions(token, user_id, created_at, last_seen_at, last_ip) "
            "VALUES(?,?,?,?,?)",
            (token, user_id, now_iso(), now_iso(), _client_ip(request)))
        conn.execute(
            "UPDATE users SET last_active_at=? "
            "WHERE id=? AND last_active_at IS NULL", (now_iso(), user_id))
        # Registration is the first login: log it, or admin stats (last
        # login / login count / IP) stay empty forever for users who only
        # ever use the registration session.
        _log_login(conn, username, user_id, True, request)
    response.set_cookie("session", token, max_age=SESSION_DAYS * 86400, httponly=True, samesite="lax", path="/")
    return {"ok": True, "user_id": user_id, "username": username, "email": email}


@app.post("/api/password/reset")
def reset_password(body: ResetPasswordBody):
    _require_email_auth()
    email = _norm_email(body.email)
    if len(body.new_password) < 6:
        raise HTTPException(400, "密码至少 6 位")
    with db() as conn:
        _verify_code(conn, email, "reset", body.code)
        row = conn.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
        if not row:
            raise HTTPException(400, "验证码不正确")
        conn.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(body.new_password), row["id"]))
        conn.execute("DELETE FROM sessions WHERE user_id=?", (row["id"],))
    return {"ok": True}


@app.post("/api/email/bind")
def bind_email(body: BindEmailBody, session: Optional[str] = Cookie(default=None)):
    _require_email_auth()
    uid = current_user_id(session)
    email = _norm_email(body.email)
    with db() as conn:
        me_row = conn.execute("SELECT email FROM users WHERE id=?", (uid,)).fetchone()
        if me_row and me_row["email"]:
            raise HTTPException(400, "已绑定邮箱，如需更换请联系管理员")
        _verify_code(conn, email, "bind", body.code)
        try:
            conn.execute("UPDATE users SET email=? WHERE id=?", (email, uid))
        except sqlite3.IntegrityError:
            raise HTTPException(409, "该邮箱已被其他账号使用")
    return {"ok": True, "email": email}


@app.post("/api/username/change")
def change_username(body: ChangeUsernameBody, session: Optional[str] = Cookie(default=None)):
    uid = current_user_id(session)
    new_name = body.username.strip()
    if len(new_name) < 3 or len(new_name) > 32:
        raise HTTPException(400, "用户名需 3-32 个字符")
    with db() as conn:
        row = conn.execute("SELECT username, email FROM users WHERE id=?", (uid,)).fetchone()
        if not row or not row["email"]:
            raise HTTPException(400, "请先绑定邮箱后再改用户名")
        if new_name == row["username"]:
            return {"ok": True, "username": new_name}
        try:
            conn.execute("UPDATE users SET username=? WHERE id=?", (new_name, uid))
        except sqlite3.IntegrityError:
            raise HTTPException(409, "用户名已存在")
    # Sessions are keyed by user_id, so renaming never logs anyone out.
    return {"ok": True, "username": new_name}


@app.post("/api/login")
def login(body: AuthBody, response: Response, request: Request):
    ident = body.username.strip()
    with db() as conn:
        # Email first, then username. A user with a bound (verified) email
        # may only log in with that email; username login is rejected.
        row = conn.execute(
            "SELECT id, username, password_hash, email, is_disabled FROM users WHERE email=?",
            (ident.lower(),)).fetchone()
        by_email = row is not None
        if row is None:
            row = conn.execute(
                "SELECT id, username, password_hash, email, is_disabled FROM users WHERE username=?",
                (ident,)).fetchone()
        if row and row["email"] and not by_email:
            _log_login(conn, ident, row["id"], False, request)
            conn.commit()  # db() skips its commit when the block raises
            raise HTTPException(401, "该账号已绑定邮箱，请使用邮箱登录")
        if not row or not check_password(body.password, row["password_hash"]):
            _log_login(conn, ident, row["id"] if row else None, False, request)
            conn.commit()  # db() skips its commit when the block raises
            raise HTTPException(401, "用户名或密码错误")
        if row["is_disabled"]:
            _log_login(conn, ident, row["id"], False, request)
            conn.commit()  # db() skips its commit when the block raises
            raise HTTPException(401, "该账号已停用，请联系管理员")
        token = secrets.token_urlsafe(32)
        conn.execute(
            "INSERT INTO sessions(token, user_id, created_at, last_seen_at, last_ip) "
            "VALUES(?,?,?,?,?)",
            (token, row["id"], now_iso(), now_iso(), _client_ip(request)))
        # Seed the user-level clock only if never active; otherwise the
        # next heartbeat credits the gap (capped) instead of login
        # silently swallowing it.
        conn.execute(
            "UPDATE users SET last_active_at=? "
            "WHERE id=? AND last_active_at IS NULL", (now_iso(), row["id"]))
        _log_login(conn, row["username"], row["id"], True, request)
    response.set_cookie("session", token, max_age=SESSION_DAYS * 86400, httponly=True, samesite="lax", path="/")
    return {"ok": True, "username": row["username"]}


@app.post("/api/logout")
def logout(response: Response, session: Optional[str] = Cookie(default=None)):
    if session:
        with db() as conn:
            conn.execute("DELETE FROM sessions WHERE token=?", (session,))
    response.delete_cookie("session", path="/")
    return {"ok": True}


@app.get("/api/me")
def me(session: Optional[str] = Cookie(default=None)):
    uid = current_user_id(session)
    with db() as conn:
        row = conn.execute(
            "SELECT username, is_admin, email, total_online_seconds, "
            "last_active_at FROM users WHERE id=?", (uid,)).fetchone()
        sess = conn.execute(
            "SELECT last_seen_at, last_ip FROM sessions WHERE token=?",
            (session,)).fetchone()
        # Same口径 as the admin card: last_login/login_count come from
        # login_log (password logins; registration counts as the first),
        # last_seen_at/last_ip from heartbeat activity. A long-lived
        # session therefore shows an old last_login next to a fresh
        # last_seen_at — that is the truth, not a stale display.
        login_rows = conn.execute(
            "SELECT created_at, ip FROM login_log "
            "WHERE user_id=? AND success=1 ORDER BY id DESC LIMIT 2",
            (uid,)).fetchall()
        last_logins = [x["created_at"] for x in login_rows]
        login_count = conn.execute(
            "SELECT COUNT(*) FROM login_log WHERE user_id=? AND success=1",
            (uid,)).fetchone()[0]
    session_ip = sess["last_ip"] if sess else None
    last_ip = session_ip or (login_rows[0]["ip"] if login_rows else None)
    return {"user_id": uid, "username": row["username"], "is_admin": bool(row["is_admin"]),
            "email": row["email"], "email_auth": EMAIL_AUTH,
            "total_online_seconds": row["total_online_seconds"] or 0,
            "last_login": last_logins[0] if last_logins else None,
            "last_logins": last_logins, "login_count": login_count,
            "last_seen_at": _latest_iso(
                row["last_active_at"],
                sess["last_seen_at"] if sess else None),
            "last_ip": last_ip,
            "last_ip_source": ("session" if session_ip
                               else "login_log" if last_ip else None)}


@app.get("/api/settings")
def get_settings(session: Optional[str] = Cookie(default=None)):
    uid = current_user_id(session)
    with db() as conn:
        row = conn.execute("SELECT refresh_seconds FROM users WHERE id=?", (uid,)).fetchone()
    return {"refresh_seconds": row["refresh_seconds"] if row else 60}


@app.post("/api/settings")
def save_settings(body: SettingsBody, session: Optional[str] = Cookie(default=None)):
    uid = current_user_id(session)
    n = body.refresh_seconds
    if n != 0 and (n < 10 or n > 600):
        raise HTTPException(400, "自动刷新时间需 10-600 秒，0 为关闭")
    with db() as conn:
        conn.execute("UPDATE users SET refresh_seconds=? WHERE id=?", (n, uid))
    _est_cache.pop(uid, None)  # payload carries refresh_seconds
    return {"ok": True, "refresh_seconds": n}


@app.post("/api/change-password")
def change_password(body: ChangePasswordBody, session: Optional[str] = Cookie(default=None)):
    uid = current_user_id(session)
    if len(body.new_password) < 6:  # same rule as register
        raise HTTPException(400, "密码至少 6 位")
    with db() as conn:
        row = conn.execute("SELECT password_hash FROM users WHERE id=?", (uid,)).fetchone()
        if not row or not check_password(body.old_password, row["password_hash"]):
            raise HTTPException(400, "旧密码不正确")
        conn.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(body.new_password), uid))
        # Invalidate all other sessions, keep the current one
        conn.execute("DELETE FROM sessions WHERE user_id=? AND token<>?", (uid, session))
    return {"ok": True}


# --- IP geolocation (v1.4.0): province/city via ip-api.com, cached
# forever in ip_geo; failures retried after 7 days. ---
IP_GEO_RETRY_SECONDS = 7 * 86400
ONLINE_WINDOW_SECONDS = 300


def _is_public_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return not (addr.is_private or addr.is_loopback or addr.is_link_local
                or addr.is_reserved or addr.is_multicast or addr.is_unspecified)


def _fetch_ip_geo(ip: str):
    """One ip-api.com lookup (sync, 2s timeout). Returns (country, region,
    city) or None on failure."""
    ticket = None
    try:
        ticket = _upstream_manager.acquire_sync(
            "ipapi", "http://ip-api.com/json/", max_wait=0)
        with httpx.Client(timeout=2.0) as client:
            resp = client.get(
                f"http://ip-api.com/json/{ip}",
                params={"lang": "zh-CN", "fields": "status,country,regionName,city"},
            )
            data = resp.json()
        if data.get("status") != "success":
            _upstream_manager.record(
                "ipapi", False, f"status={data.get('status')}", ticket)
            return None
        _upstream_manager.record("ipapi", True, ticket=ticket)
        return (data.get("country") or "", data.get("regionName") or "",
                data.get("city") or "")
    except _upstream_reg.UpstreamSuppressed:
        return False  # 熔断/预算抑制：不记失败、不写缓存，等下次再查
    except Exception as e:
        _upstream_manager.record(
            "ipapi", False, f"{type(e).__name__}: {e}", ticket)
        return None
    finally:
        _upstream_manager.release(ticket)


def _ip_region(conn, ip: Optional[str]) -> str:
    """Human-readable region for an IP: '广东省 深圳市', country prefixed
    when not 中国； private/invalid IPs -> '内网/未知'."""
    if not ip or not _is_public_ip(ip):
        return "内网/未知"
    row = conn.execute(
        "SELECT country, region, city, fetched_at FROM ip_geo WHERE ip=?", (ip,)
    ).fetchone()
    if row is None or (not row["region"] and not row["city"]
                        and time.time() - row["fetched_at"] >= IP_GEO_RETRY_SECONDS):
        got = _fetch_ip_geo(ip)
        if got is False:
            return "未知"  # suppressed upstream: retry next time, no cache row
        country, region, city = got if got else ("", "", "")
        conn.execute(
            "INSERT INTO ip_geo(ip, country, region, city, fetched_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(ip) DO UPDATE SET country=excluded.country, "
            "region=excluded.region, city=excluded.city, fetched_at=excluded.fetched_at",
            (ip, country, region, city, time.time()),
        )
        conn.commit()
    else:
        country, region, city = row["country"] or "", row["region"] or "", row["city"] or ""
    parts = []
    if country and country != "中国":
        parts.append(country)
    if region:
        parts.append(region)
    if city and city != region:
        parts.append(city)
    return " ".join(parts) if parts else "未知"


# ---------------------------------------------------------------- admin (v1.2.0)
def _log_admin_op(conn, admin_id, admin_username, action, target_type=None,
                  target_id=None, detail=None):
    """Best-effort audit row; never breaks the admin action itself."""
    try:
        conn.execute(
            "INSERT INTO admin_ops_log(admin_id, admin_username, action, "
            "target_type, target_id, detail, created_at) VALUES(?,?,?,?,?,?,?)",
            (admin_id, admin_username, action, target_type,
             str(target_id) if target_id is not None else None,
             detail, now_iso()))
    except Exception:
        pass


def _admin_name(conn, admin_id):
    row = conn.execute("SELECT username FROM users WHERE id=?", (admin_id,)).fetchone()
    return row["username"] if row else ""


class AdminPasswordBody(BaseModel):
    password: str


@app.get("/api/admin/users")
def admin_list_users(session: Optional[str] = Cookie(default=None)):
    require_admin(session)
    now = datetime.now(timezone.utc)
    with db() as conn:
        rows = conn.execute(
            "SELECT u.id, u.username, u.is_admin, u.is_disabled, u.created_at, u.email, "
            "u.total_online_seconds, u.last_active_at, "
            "(SELECT COUNT(*) FROM user_funds WHERE user_id=u.id) AS fund_count, "
            "(SELECT MAX(created_at) FROM login_log WHERE user_id=u.id AND success=1) AS last_login, "
            "(SELECT COUNT(*) FROM login_log WHERE user_id=u.id AND success=1) AS login_count, "
            "(SELECT MAX(last_seen_at) FROM sessions WHERE user_id=u.id) AS last_seen_at, "
            # IP of the most recently active session that has one; the
            # login_log IPs below are only a fallback for sessions that
            # predate sessions.last_ip.
            "(SELECT last_ip FROM sessions WHERE user_id=u.id "
            " AND last_ip IS NOT NULL AND last_ip<>'' "
            " ORDER BY COALESCE(last_seen_at, created_at) DESC, created_at DESC "
            " LIMIT 1) AS session_ip, "
            "(SELECT ip FROM login_log WHERE user_id=u.id AND success=1 ORDER BY id DESC LIMIT 1) AS last_ip_ok, "
            "(SELECT ip FROM login_log WHERE user_id=u.id ORDER BY id DESC LIMIT 1) AS last_ip_any "
            "FROM users u ORDER BY u.created_at, u.id"
        ).fetchall()
        users = []
        for r in rows:
            last_seen_at = _latest_iso(r["last_seen_at"], r["last_active_at"])
            last_seen = _parse_iso(last_seen_at)
            online = bool(last_seen and (now - last_seen).total_seconds() <= ONLINE_WINDOW_SECONDS)
            last_logins = [x["created_at"] for x in conn.execute(
                "SELECT created_at FROM login_log WHERE user_id=? AND success=1 "
                "ORDER BY id DESC LIMIT 2", (r["id"],)
            ).fetchall()]
            # 最近 IP: latest session activity wins; login_log only as a
            # labelled fallback (it can be weeks old on a long session).
            last_ip = r["session_ip"] or r["last_ip_ok"] or r["last_ip_any"]
            last_ip_source = ("session" if r["session_ip"]
                              else "login_log" if last_ip else None)
            users.append({
                "id": r["id"], "username": r["username"], "is_admin": bool(r["is_admin"]),
                "is_disabled": bool(r["is_disabled"]),
                "created_at": r["created_at"], "fund_count": r["fund_count"],
                "last_login": r["last_login"], "email": r["email"],
                "online": online, "last_seen_at": last_seen_at,
                "last_ip": last_ip, "last_ip_source": last_ip_source,
                "ip_region": _ip_region(conn, last_ip) if last_ip else "暂无记录",
                "total_online_seconds": r["total_online_seconds"] or 0,
                "login_count": r["login_count"], "last_logins": last_logins,
            })
    return {"users": users}


class AdminCreateUserBody(BaseModel):
    username: str
    password: str
    email: Optional[str] = None


@app.post("/api/admin/users")
def admin_create_user(body: AdminCreateUserBody, session: Optional[str] = Cookie(default=None)):
    require_admin(session)
    username = body.username.strip()
    if len(username) < 3 or len(username) > 32:
        raise HTTPException(400, "用户名需 3-32 个字符")
    if len(body.password) < 6:
        raise HTTPException(400, "密码至少 6 位")
    email = _norm_email(body.email) if (body.email or "").strip() else None
    with db() as conn:
        try:
            cur = conn.execute(
                "INSERT INTO users(username, password_hash, created_at, email) VALUES(?,?,?,?)",
                (username, hash_password(body.password), now_iso(), email),
            )
        except sqlite3.IntegrityError:
            raise HTTPException(409, "用户名或邮箱已存在")
        user_id = cur.lastrowid
        _log_admin_op(conn, require_admin(session), _admin_name(conn, require_admin(session)),
                      "user.create", "user", user_id, username)
    return {"ok": True, "user_id": user_id, "username": username, "email": email}


@app.delete("/api/admin/users/{user_id}")
def admin_delete_user(user_id: int, session: Optional[str] = Cookie(default=None)):
    uid = require_admin(session)
    if user_id == uid:
        raise HTTPException(400, "不能删除自己")
    with db() as conn:
        row = conn.execute("SELECT username, is_admin FROM users WHERE id=?", (user_id,)).fetchone()
        if not row:
            raise HTTPException(404, "用户不存在")
        if row["is_admin"]:
            raise HTTPException(400, "不能删除管理员")
        _log_admin_op(conn, uid, _admin_name(conn, uid),
                      "user.delete", "user", user_id, row["username"])
        conn.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM user_funds WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM user_holdings WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM user_holding_prefs WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM user_holding_categories WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM user_holding_cat_migrated WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM user_categories WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM users WHERE id=?", (user_id,))
    _est_cache.pop(user_id, None)
    _series_cache.pop(user_id, None)
    return {"ok": True}


@app.post("/api/admin/users/{user_id}/password")
def admin_reset_password(user_id: int, body: AdminPasswordBody, session: Optional[str] = Cookie(default=None)):
    require_admin(session)
    if len(body.password) < 6:
        raise HTTPException(400, "密码至少 6 位")
    with db() as conn:
        row = conn.execute("SELECT id FROM users WHERE id=?", (user_id,)).fetchone()
        if not row:
            raise HTTPException(404, "用户不存在")
        conn.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(body.password), user_id))
        conn.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
        _log_admin_op(conn, require_admin(session), _admin_name(conn, require_admin(session)),
                      "user.password", "user", user_id)
    return {"ok": True}


@app.post("/api/admin/users/{user_id}/disable")
def admin_disable_user(user_id: int, session: Optional[str] = Cookie(default=None)):
    """Disable a user: keeps all history/data, blocks login, drops sessions.
    Prefer over delete; admin accounts and self cannot be disabled."""
    uid = require_admin(session)
    if user_id == uid:
        raise HTTPException(400, "不能停用自己")
    with db() as conn:
        row = conn.execute("SELECT username, is_admin FROM users WHERE id=?", (user_id,)).fetchone()
        if not row:
            raise HTTPException(404, "用户不存在")
        if row["is_admin"]:
            raise HTTPException(400, "不能停用管理员")
        conn.execute("UPDATE users SET is_disabled=1 WHERE id=?", (user_id,))
        conn.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
        _log_admin_op(conn, uid, _admin_name(conn, uid),
                      "user.disable", "user", user_id, row["username"])
    _est_cache.pop(user_id, None)
    _series_cache.pop(user_id, None)
    return {"ok": True}


@app.post("/api/admin/users/{user_id}/enable")
def admin_enable_user(user_id: int, session: Optional[str] = Cookie(default=None)):
    uid = require_admin(session)
    with db() as conn:
        row = conn.execute("SELECT username FROM users WHERE id=?", (user_id,)).fetchone()
        if not row:
            raise HTTPException(404, "用户不存在")
        conn.execute("UPDATE users SET is_disabled=0 WHERE id=?", (user_id,))
        _log_admin_op(conn, uid, _admin_name(conn, uid),
                      "user.enable", "user", user_id, row["username"])
    return {"ok": True}


@app.get("/api/admin/ops-logs")
def admin_ops_logs(type: str = "", date: str = "", limit: int = 200,
                   session: Optional[str] = Cookie(default=None)):
    """Admin ops log, newest first. type filters by action prefix
    (backup/notice/user/password/upload); date filters YYYY-MM-DD (local)."""
    require_admin(session)
    limit = max(1, min(limit, 500))
    conds, params = [], []
    if type:
        conds.append("action LIKE ?")
        params.append(type.strip() + ".%")
    if date:
        conds.append("substr(created_at, 1, 10) = ?")
        params.append(date.strip())
    where = ("WHERE " + " AND ".join(conds)) if conds else ""
    with db() as conn:
        rows = conn.execute(
            "SELECT admin_username, action, target_type, target_id, detail, created_at "
            f"FROM admin_ops_log {where} ORDER BY id DESC LIMIT ?",
            (*params, limit)).fetchall()
    return {"logs": [
        {"admin": r["admin_username"], "action": r["action"],
         "target_type": r["target_type"], "target_id": r["target_id"],
         "detail": r["detail"], "created_at": r["created_at"]}
        for r in rows
    ]}


@app.get("/api/admin/login-logs")
def admin_login_logs(limit: int = 200, session: Optional[str] = Cookie(default=None)):
    require_admin(session)
    limit = max(1, min(limit, 500))
    with db() as conn:
        rows = conn.execute(
            "SELECT username, user_id, success, ip, user_agent, created_at "
            "FROM login_log ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return {"logs": [
        {"username": r["username"], "user_id": r["user_id"], "success": bool(r["success"]),
         "ip": r["ip"], "user_agent": (r["user_agent"] or "")[:120], "created_at": r["created_at"]}
        for r in rows
    ]}


# ---------------------------------------------------------------- admin notice
class NoticeBody(BaseModel):
    message: str


@app.get("/api/notice")
def get_notice(session: Optional[str] = Cookie(default=None)):
    """Latest admin notice for any logged-in user (message None = none)."""
    current_user_id(session)
    with db() as conn:
        row = conn.execute(
            "SELECT message, created_at FROM admin_notice WHERE id=1").fetchone()
    if not row:
        return {"message": None, "created_at": None}
    return {"message": row["message"], "created_at": row["created_at"]}


@app.post("/api/admin/notice")
def admin_publish_notice(body: NoticeBody, session: Optional[str] = Cookie(default=None)):
    """Publish the (single) admin notice; overwrites the previous one."""
    require_admin(session)
    msg = (body.message or "").strip()
    if not msg:
        raise HTTPException(400, "通知内容不能为空")
    if len(msg) > 500:
        raise HTTPException(400, "通知内容最多 500 字")
    with db() as conn:
        conn.execute(
            "INSERT INTO admin_notice(id, message, created_at) VALUES(1,?,?) "
            "ON CONFLICT(id) DO UPDATE SET message=excluded.message, "
            "created_at=excluded.created_at", (msg, time.time()))
        _log_admin_op(conn, require_admin(session), _admin_name(conn, require_admin(session)),
                      "notice.publish", "notice", 1, msg[:120])
    return {"ok": True}


@app.post("/api/admin/notice/clear")
def admin_clear_notice(session: Optional[str] = Cookie(default=None)):
    uid = require_admin(session)
    with db() as conn:
        conn.execute("DELETE FROM admin_notice WHERE id=1")
        _log_admin_op(conn, uid, _admin_name(conn, uid), "notice.clear", "notice", 1)
    return {"ok": True}

# ---------------------------------------------------------------- feedback
# Bug-report tickets (2026-12-01): users file a ticket from the floating
# customer-service button (description required, screenshot optional,
# any size, image magic bytes only); admins triage in 管理页 > 问题反馈.
# States: pending -> processed -> closed; the owner may close from
# pending or processed, closed is terminal. No email anywhere in this
# flow (Tristan 2026-12-01: no new-ticket / processed / closed mails).
# Screenshots live on disk under FEEDBACK_DIR, named <id>.<ext>; the DB
# only stores the relative path.

_FEEDBACK_STATUSES = ("pending", "processed", "closed")


def _feedback_image_ext(raw: bytes):
    """Image extension by magic bytes (PNG/JPEG/GIF/BMP/WebP), else None."""
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if raw[:3] == b"\xff\xd8\xff":
        return "jpg"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if raw[:2] == b"BM":
        return "bmp"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "webp"
    return None


def _feedback_dict(r):
    d = {
        "id": r["id"], "user_id": r["user_id"],
        "description": r["description"],
        "has_screenshot": bool(r["screenshot_path"]),
        "page": r["page"], "app_version": r["app_version"],
        "user_agent": r["user_agent"], "status": r["status"],
        "created_at": r["created_at"], "updated_at": r["updated_at"],
    }
    if "username" in r.keys():
        d["username"] = r["username"]
    return d


@app.post("/api/feedback")
async def submit_feedback(request: Request,
                          description: str = Form(...),
                          page: str = Form(""),
                          app_version: str = Form(""),
                          screenshot: UploadFile = File(None),
                          session: Optional[str] = Cookie(default=None)):
    """File a feedback ticket. Description required; screenshot optional
    (image magic bytes only, no size limit — the original is kept)."""
    uid = current_user_id(session)
    desc = (description or "").strip()
    if not desc:
        raise HTTPException(400, "问题描述不能为空")
    if len(desc) > 2000:
        raise HTTPException(400, "问题描述最多 2000 字")
    raw = None
    ext = None
    if screenshot is not None:
        raw = await screenshot.read()
        if raw:
            ext = _feedback_image_ext(raw)
            if not ext:
                raise HTTPException(400, "不是有效的图片文件")
    now = now_iso()
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO feedback_tickets(user_id, description, screenshot_path, "
            "page, app_version, user_agent, status, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?, 'pending',?,?)",
            (uid, desc, None, (page or "")[:100],
             ((app_version or "")[:50] or APP_VERSION),
             (request.headers.get("user-agent", "") or "")[:200], now, now))
        tid = cur.lastrowid
        if raw:
            FEEDBACK_DIR.mkdir(parents=True, exist_ok=True)
            (FEEDBACK_DIR / f"{tid}.{ext}").write_bytes(raw)
            conn.execute("UPDATE feedback_tickets SET screenshot_path=? WHERE id=?",
                         (f"feedback_shots/{tid}.{ext}", tid))
    return {"id": tid, "status": "pending"}


@app.get("/api/feedback/mine")
def my_feedback(session: Optional[str] = Cookie(default=None)):
    """Own tickets, newest (largest id) first."""
    uid = current_user_id(session)
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM feedback_tickets WHERE user_id=? ORDER BY id DESC",
            (uid,)).fetchall()
    return {"tickets": [_feedback_dict(r) for r in rows]}


@app.post("/api/feedback/{ticket_id}/close")
def close_feedback(ticket_id: int, session: Optional[str] = Cookie(default=None)):
    """Close own ticket; pending/processed can close, closed is terminal."""
    uid = current_user_id(session)
    now = now_iso()
    with db() as conn:
        row = conn.execute(
            "SELECT status FROM feedback_tickets WHERE id=? AND user_id=?",
            (ticket_id, uid)).fetchone()
        if not row:
            raise HTTPException(404, "工单不存在")
        if row["status"] == "closed":
            raise HTTPException(400, "工单已关闭")
        conn.execute("UPDATE feedback_tickets SET status='closed', updated_at=? WHERE id=?",
                     (now, ticket_id))
    return {"ok": True, "status": "closed"}


@app.get("/api/feedback/{ticket_id}/screenshot")
def feedback_screenshot(ticket_id: int, session: Optional[str] = Cookie(default=None)):
    """Original screenshot; owner or admin only. Served by id so the
    on-disk name never leaks a path."""
    uid = current_user_id(session)
    with db() as conn:
        row = conn.execute(
            "SELECT screenshot_path, user_id FROM feedback_tickets WHERE id=?",
            (ticket_id,)).fetchone()
        if not row or not row["screenshot_path"]:
            raise HTTPException(404, "截图不存在")
        is_admin = conn.execute(
            "SELECT is_admin FROM users WHERE id=?", (uid,)).fetchone()
    if row["user_id"] != uid and not (is_admin and is_admin["is_admin"]):
        raise HTTPException(404, "截图不存在")
    # Resolve under FEEDBACK_DIR by basename only: the DB stores a
    # relative path, and the name is always <id>.<ext> from the submit.
    path = FEEDBACK_DIR / Path(row["screenshot_path"]).name
    if not path.is_file():
        raise HTTPException(404, "截图不存在")
    media = {"png": "image/png", "jpg": "image/jpeg", "gif": "image/gif",
             "bmp": "image/bmp", "webp": "image/webp"}.get(
                 path.suffix.lstrip("."), "image/png")
    return FileResponse(path, media_type=media)


@app.get("/api/admin/feedback")
def admin_list_feedback(session: Optional[str] = Cookie(default=None)):
    """All tickets, newest first, with submitter username."""
    require_admin(session)
    with db() as conn:
        rows = conn.execute(
            "SELECT f.*, u.username FROM feedback_tickets f "
            "LEFT JOIN users u ON u.id=f.user_id ORDER BY f.id DESC").fetchall()
    return {"tickets": [_feedback_dict(r) for r in rows]}


@app.post("/api/admin/feedback/{ticket_id}/processed")
def admin_mark_feedback_processed(ticket_id: int, session: Optional[str] = Cookie(default=None)):
    """Mark a pending ticket processed; only pending -> processed."""
    uid = require_admin(session)
    now = now_iso()
    with db() as conn:
        row = conn.execute("SELECT status FROM feedback_tickets WHERE id=?",
                           (ticket_id,)).fetchone()
        if not row:
            raise HTTPException(404, "工单不存在")
        if row["status"] != "pending":
            raise HTTPException(400, "只有待处理的工单可以标为已处理")
        conn.execute("UPDATE feedback_tickets SET status='processed', updated_at=? WHERE id=?",
                     (now, ticket_id))
        _log_admin_op(conn, uid, _admin_name(conn, uid),
                      "feedback.processed", "feedback", ticket_id)
    return {"ok": True, "status": "processed"}



# ---------------------------------------------------------------- feature dots
# New-feature red dots (2026-12-03, WeChat style): a small red dot on a
# feature button until the user opens it once; seen state is per user on
# the server, so it survives device switches. To badge a new feature:
# add its key to _FEATURE_KEYS, render a .feature-dot in its button, and
# call markFeatureSeen(key) when the feature opens.
_FEATURE_KEYS = ("feedback",)


@app.get("/api/features/unseen")
def unseen_features(session: Optional[str] = Cookie(default=None)):
    """Registered feature keys this user has not opened yet."""
    uid = current_user_id(session)
    with db() as conn:
        seen = {r[0] for r in conn.execute(
            "SELECT feature_key FROM feature_seen WHERE user_id=?", (uid,))}
    return {"unseen": [k for k in _FEATURE_KEYS if k not in seen]}


@app.post("/api/features/{key}/seen")
def mark_feature_seen(key: str, session: Optional[str] = Cookie(default=None)):
    """Mark a feature seen; idempotent (repeat calls are no-ops)."""
    uid = current_user_id(session)
    if key not in _FEATURE_KEYS:
        raise HTTPException(400, "未知功能")
    with db() as conn:
        conn.execute(
            "INSERT INTO feature_seen(user_id, feature_key, seen_at) VALUES(?,?,?) "
            "ON CONFLICT(user_id, feature_key) DO UPDATE SET seen_at=excluded.seen_at",
            (uid, key, now_iso()))
    return {"ok": True, "key": key}


# ---------------------------------------------------------------- backup
# System backup & restore (admin only). A backup is a consistent SQLite
# copy (sqlite3 backup API, WAL-safe) in BACKUP_DIR, gzip-compressed to
# .db.gz to save space (v1.4.0; legacy plain .db backups from v1.4.0
# still list/download/restore), plus a .json sidecar with metadata.
# Retention: newest BACKUP_KEEP across all kinds. Restore copies the
# backup INTO the live DB via the backup API (no file swap, so WAL stays
# consistent), then re-runs init_db() so every migration applies — old
# backups restore into new code. Version is recorded for information
# only and never blocks a restore.

def _backup_sidecar(path: Path) -> Path:
    """Sidecar .json for a backup file (.db or .db.gz): same stem."""
    name = path.name
    if name.endswith(".gz"):
        name = name[:-3]
    if name.endswith(".db"):
        name = name[:-3]
    return path.with_name(name + ".json")


def _backup_stamp_str(path: Path) -> str:
    """Filename without .db/.db.gz suffixes, for timestamp parsing."""
    name = path.name
    if name.endswith(".gz"):
        name = name[:-3]
    if name.endswith(".db"):
        name = name[:-3]
    return name


def _backup_entry(path: Path) -> dict:
    meta = {}
    sidecar = _backup_sidecar(path)
    if sidecar.is_file():
        try:
            meta = json.loads(sidecar.read_text(encoding="utf-8"))
        except Exception:
            meta = {}
    if not meta.get("created_at"):
        # Sidecar missing/corrupt (e.g. a .db copied in by hand): derive
        # the timestamp from the filename.
        try:
            dt = datetime.strptime(_backup_stamp_str(path), "fund-backup-%Y%m%d-%H%M%S").replace(tzinfo=CN_TZ)
            meta["created_at"] = dt.isoformat()
        except ValueError:
            meta["created_at"] = datetime.fromtimestamp(path.stat().st_mtime, CN_TZ).isoformat()
    return {
        "name": path.name,
        "created_at": meta.get("created_at", ""),
        "kind": meta.get("kind") or "manual",
        "size_bytes": path.stat().st_size,
        "app_version": meta.get("app_version") or "",
        "compressed": path.name.endswith(".gz"),
    }


def _list_backups() -> list:
    if not BACKUP_DIR.is_dir():
        return []
    paths = [p for p in list(BACKUP_DIR.glob("*.db")) + list(BACKUP_DIR.glob("*.db.gz"))
             if BACKUP_NAME_RE.fullmatch(p.name)]
    # Timestamped names sort chronologically; newest first.
    return [_backup_entry(p) for p in sorted(paths, key=lambda p: p.name, reverse=True)]


def _prune_backups():
    entries = _list_backups()
    for e in entries[BACKUP_KEEP:]:
        p = BACKUP_DIR / e["name"]
        p.unlink(missing_ok=True)
        _backup_sidecar(p).unlink(missing_ok=True)


def _make_backup(kind: str) -> dict:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    created = datetime.now(CN_TZ)
    stamp = created
    while True:  # same-second collisions bump the filename stamp
        name = f"fund-backup-{stamp:%Y%m%d-%H%M%S}.db.gz"
        dest = BACKUP_DIR / name
        legacy = BACKUP_DIR / f"fund-backup-{stamp:%Y%m%d-%H%M%S}.db"
        if not dest.exists() and not legacy.exists():
            break
        stamp += timedelta(seconds=1)
    raw = BACKUP_DIR / (name + ".rawtmp")
    try:
        src = sqlite3.connect(DB_PATH)
        try:
            dst = sqlite3.connect(raw)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        with open(raw, "rb") as fin, gzip.open(dest, "wb") as fout:
            shutil.copyfileobj(fin, fout)
    finally:
        raw.unlink(missing_ok=True)
    meta = {"created_at": created.isoformat(), "app_version": APP_VERSION,
            "kind": kind, "size_bytes": dest.stat().st_size, "compressed": True}
    _backup_sidecar(dest).write_text(
        json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    _prune_backups()
    return {"name": name, **meta}


def _restore_backup(name: str) -> dict:
    """Validate + restore one backup into the live DB. Returns the
    pre-restore backup entry. Raises ValueError on an unusable file.
    Accepts both gzip-compressed (.db.gz, current) and legacy plain
    (.db, v1.4.0) backups."""
    path = BACKUP_DIR / name
    # Materialize a plain .db temp file first (gunzip when needed). This
    # also snapshots the target: the pre-restore backup below prunes to
    # BACKUP_KEEP and could delete the very file being restored (when it
    # is among the oldest), which would leave sqlite3.connect() to create
    # an empty DB and copy that over the live one.
    tmp = BACKUP_DIR / (name + ".restore-tmp")
    try:
        if name.endswith(".gz"):
            try:
                with gzip.open(path, "rb") as fin, open(tmp, "wb") as fout:
                    shutil.copyfileobj(fin, fout)
            except (OSError, EOFError):
                raise ValueError("备份文件解压失败，不是有效的 gzip 备份")
        else:
            shutil.copyfile(path, tmp)
        try:
            conn = sqlite3.connect(tmp.as_uri() + "?mode=ro", uri=True)
            try:
                ok = conn.execute("PRAGMA integrity_check").fetchone()[0]
                has_users = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'").fetchone()
            finally:
                conn.close()
        except sqlite3.Error:
            raise ValueError("备份文件不是有效的 SQLite 数据库")
        if ok != "ok":
            raise ValueError("备份文件完整性校验失败")
        if not has_users:
            raise ValueError("备份文件缺少 users 表，不是有效的系统备份")
        pre = _make_backup("pre-restore")
        src = sqlite3.connect(tmp)
        try:
            dst = sqlite3.connect(DB_PATH)
            try:
                dst.execute("PRAGMA busy_timeout=10000")
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
    finally:
        tmp.unlink(missing_ok=True)
    init_db()  # apply all migrations so old backups work on new code
    return pre


def _next_backup_time(now: datetime) -> datetime:
    """Next 01:00 (Asia/Shanghai) after now (same day if before 01:00).
    01:00, not 00:00: the midnight cache rollover is the first-paint
    window — a backup then competes with the fresh-load burst."""
    nxt = now.replace(hour=1, minute=0, second=0, microsecond=0)
    if nxt <= now:
        nxt += timedelta(days=1)
    return nxt


async def _backup_loop():
    """Daily 01:00 (Asia/Shanghai) automatic backup; creates one initial
    backup at startup when none exists so the feature is visibly on."""
    await asyncio.sleep(15)
    try:
        if not _list_backups():
            entry = await asyncio.to_thread(_make_backup, "auto")
            _wstat("backup", last_run=time.time(),
                   last_result=f"initial backup {entry['name']}")
            print(f"[backup] initial backup {entry['name']}", flush=True)
    except Exception as e:
        log_error("backup", f"initial backup failed: {e!r}")
        print(f"[backup] initial backup failed: {e!r}", flush=True)
    while True:
        now = datetime.now(CN_TZ)
        nxt = _next_backup_time(now)
        _wstat("backup", next_run=nxt.timestamp())
        await asyncio.sleep(max(1.0, (nxt - now).total_seconds()))
        try:
            entry = await asyncio.to_thread(_make_backup, "auto")
            _wstat("backup", last_run=time.time(),
                   last_result=f"daily backup {entry['name']}")
            print(f"[backup] daily backup {entry['name']}", flush=True)
        except Exception as e:
            log_error("backup", f"daily backup failed: {e!r}")
            _wstat("backup", last_run=time.time(),
                   last_result=f"failed: {e!r}")
            print(f"[backup] daily backup failed: {e!r}", flush=True)


@app.get("/api/admin/backups")
def admin_list_backups(session: Optional[str] = Cookie(default=None)):
    require_admin(session)
    return {"backups": _list_backups()}


@app.get("/api/admin/drift")
def admin_drift(threshold: float = DRIFT_THRESHOLD_PCT,
                session: Optional[str] = Cookie(default=None)):
    """Drift monitor v1: mean |TrueNAV − official| daily-change deviation
    per fund, read straight from the stored fund_beta backtest MAE
    (60 NAV days, calibrated MAE preferred). Pure DB read — no live
    calls, no recompute; stale beta rows refresh via the existing
    daily _ensure_beta background path. Scope: distinct funds from
    every user's watchlist plus holding-only funds (name falls back
    to the fund code when the fund is in no watchlist)."""
    require_admin(session)
    if threshold <= 0 or threshold > 10:
        raise HTTPException(400, "阈值须在 0–10 之间")
    with db() as conn:
        names = {r["fund_code"]: r["fund_name"] for r in conn.execute(
            "SELECT fund_code, MIN(fund_name) AS fund_name FROM user_funds "
            "GROUP BY fund_code").fetchall()}
        for r in conn.execute(
                "SELECT DISTINCT fund_code FROM user_holdings").fetchall():
            names.setdefault(r["fund_code"], r["fund_code"])
        beta = {r["fund_code"]: dict(r) for r in conn.execute(
            "SELECT * FROM fund_beta").fetchall()}
        try:
            for r in conn.execute(
                    "SELECT * FROM fund_bond_beta WHERE n>0").fetchall():
                beta[r["fund_code"]] = dict(r)
        except Exception:
            pass
    rows = drift_rows(beta, names, threshold)
    over = sum(1 for r in rows if r["status"] == "over")
    unknown = sum(1 for r in rows if r["status"] == "unknown")
    return {"threshold": threshold, "window_days": DRIFT_WINDOW_DAYS,
            "total": len(rows), "over_count": over,
            "unknown_count": unknown, "funds": rows}


@app.post("/api/admin/backups")
async def admin_create_backup(session: Optional[str] = Cookie(default=None)):
    require_admin(session)
    try:
        entry = await asyncio.to_thread(_make_backup, "manual")
    except Exception as e:
        log_error("backup", f"manual backup failed: {e!r}")
        raise HTTPException(500, f"备份失败：{e}")
    _wstat("backup", last_run=time.time(),
           last_result=f"manual backup {entry['name']}")
    with db() as conn:
        _log_admin_op(conn, require_admin(session), _admin_name(conn, require_admin(session)),
                      "backup.create", "backup", entry["name"], "manual")
    return {"ok": True, "backup": entry}


@app.post("/api/admin/backups/upload")
async def admin_upload_backup(file: UploadFile = File(...),
                              session: Optional[str] = Cookie(default=None)):
    """Upload a local .db.gz backup: gzip magic + gunzip + SQLite header +
    integrity_check + users/user_funds validation, then it joins the
    backup list (kind "upload") and is restorable like any other backup."""
    uid = require_admin(session)
    name = (file.filename or "").strip()
    if not name.endswith(".db.gz"):
        raise HTTPException(400, "只接受 .db.gz 备份文件")
    raw = await file.read()
    if len(raw) > 500 * 1024 * 1024:
        raise HTTPException(400, "备份文件过大（上限 500MB）")
    if raw[:2] != b"\x1f\x8b":
        raise HTTPException(400, "备份文件不是有效的 gzip 备份")
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    tmp = BACKUP_DIR / (f"upload-{int(time.time())}.tmpdb")
    try:
        try:
            data = gzip.decompress(raw)
        except (OSError, EOFError):
            raise HTTPException(400, "备份文件解压失败，不是有效的 gzip 备份")
        if data[:16] != b"SQLite format 3\x00":
            raise HTTPException(400, "备份文件不是有效的 SQLite 数据库")
        tmp.write_bytes(data)
        try:
            conn = sqlite3.connect(tmp.as_uri() + "?mode=ro", uri=True)
            try:
                ok = conn.execute("PRAGMA integrity_check").fetchone()[0]
                tables = {r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
            finally:
                conn.close()
        except sqlite3.Error:
            raise HTTPException(400, "备份文件不是有效的 SQLite 数据库")
        if ok != "ok":
            raise HTTPException(400, "备份文件完整性校验失败")
        missing = {"users", "user_funds"} - tables
        if missing:
            raise HTTPException(400, "备份文件缺少核心表（" + "、".join(sorted(missing)) + "），不是有效的系统备份")
        created = datetime.now(CN_TZ)
        stamp = created
        while True:
            dest_name = f"fund-backup-{stamp:%Y%m%d-%H%M%S}.db.gz"
            dest = BACKUP_DIR / dest_name
            if not dest.exists():
                break
            stamp += timedelta(seconds=1)
        dest.write_bytes(raw)
        meta = {"created_at": created.isoformat(), "app_version": APP_VERSION,
                "kind": "upload", "size_bytes": dest.stat().st_size, "compressed": True}
        _backup_sidecar(dest).write_text(
            json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        _prune_backups()
    finally:
        tmp.unlink(missing_ok=True)
    with db() as conn:
        _log_admin_op(conn, uid, _admin_name(conn, uid),
                      "backup.upload", "backup", dest_name)
    return {"ok": True, "backup": {"name": dest_name, **meta}}


@app.get("/api/admin/backups/{name}/download")
def admin_download_backup(name: str, session: Optional[str] = Cookie(default=None)):
    require_admin(session)
    if not BACKUP_NAME_RE.fullmatch(name):
        raise HTTPException(400, "备份文件名不合法")
    path = BACKUP_DIR / name
    if not path.is_file():
        raise HTTPException(404, "备份不存在")
    return FileResponse(path, filename=name, media_type="application/octet-stream")


@app.get("/api/backup/download")
def backup_download_latest(latest: int = 1, session: Optional[str] = Cookie(default=None)):
    """Download the newest backup (.db.gz), so a prod backup can be pulled
    to a test DB. Admin session cookie only (require_admin: 401 when not
    logged in, 403 when not admin). No path/filename parameter is accepted
    — the file served is always the newest .db.gz inside BACKUP_DIR, picked
    via _list_backups (names already constrained by BACKUP_NAME_RE), so
    there is nothing to traverse. latest must be 1: only the newest
    backup is downloadable through this endpoint; no file list is
    exposed."""
    require_admin(session)
    if latest != 1:
        raise HTTPException(400, "仅支持 latest=1（只下载最新备份）")
    gz = [e for e in _list_backups() if e["name"].endswith(".gz")]
    if not gz:
        raise HTTPException(404, "暂无备份")
    name = gz[0]["name"]
    if not BACKUP_NAME_RE.fullmatch(name):
        raise HTTPException(404, "备份不存在")
    path = BACKUP_DIR / name
    if not path.is_file():
        raise HTTPException(404, "备份不存在")
    return FileResponse(path, filename=name, media_type="application/gzip")


class RestoreBody(BaseModel):
    confirm: str = ""


@app.post("/api/admin/backups/{name}/restore")
async def admin_restore_backup(name: str, body: RestoreBody = None,
                               session: Optional[str] = Cookie(default=None)):
    """Restore requires confirm == "RESTORE" (typed twice-confirmed in UI);
    a pre-restore backup of current data is made first (existing logic)."""
    uid = require_admin(session)
    if not body or body.confirm != "RESTORE":
        raise HTTPException(400, "恢复需输入 RESTORE 确认")
    if not BACKUP_NAME_RE.fullmatch(name):
        raise HTTPException(400, "备份文件名不合法")
    if not (BACKUP_DIR / name).is_file():
        raise HTTPException(404, "备份不存在")
    try:
        pre = await asyncio.to_thread(_restore_backup, name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    # Data was replaced wholesale: drop every in-memory cache (DB-backed
    # caches like holdings/nav/trends/industry came with the restore).
    _quote_cache.update(at=0.0, quotes={})
    _est_cache.clear()
    _series_cache.clear()
    for t in list(_est_tasks.values()) + list(_series_tasks.values()):
        t.cancel()
    _est_tasks.clear()
    _series_tasks.clear()
    with db() as conn:
        _log_admin_op(conn, uid, _admin_name(conn, uid),
                      "backup.restore", "backup", name,
                      f"pre-restore {pre['name']}")
    return {"ok": True, "restored": name, "pre_restore_backup": pre["name"],
            "note": "已恢复；会话来自恢复后的数据库，如当前会话不在其中请重新登录"}


# ---------------------------------------------------------------- upstream
# 上游接口统一管理（2026-12-18）：登记表（名称/用途/预算/并发/熔断/
# 超时/静默组）在 upstream_registry.py 单一事实源；放行与记账走
# _upstream_manager。以下别名供既有代码/测试兼容，值全部派生自登记表。
_SOURCE_CATALOG = [(spec.key, spec.name, spec.provider, spec.purpose,
                    spec.role) for spec in _upstream_reg.SPECS]
_SOURCE_KEYS = list(_upstream_reg.SOURCE_KEYS)
_SOURCE_GROUPS = list(_upstream_reg.SOURCE_GROUPS)
_CRITICAL_SOURCES = _upstream_reg.CRITICAL_SOURCES
_FLOW_WINDOW = _upstream_reg.FLOW_WINDOW
_source_stats = _upstream_manager.stats  # 与 manager 同一 dict 对象
_classify_source = _upstream_reg.classify


def _record_source(url: str, ok: bool, err: Optional[str] = None):
    """Record one upstream call outcome via the registry. Never raises."""
    try:
        _upstream_manager.record(_classify_source(url), ok, err)
    except Exception:
        pass


_EMPTY_PAYLOAD_ERR = "200 空数据（疑似软限流）"
_BAD_JSON_ERR = "200 非 JSON 响应（疑似软限流）"
_JSON_INVALID = object()


def _resp_json(resp):
    try:
        return resp.json()
    except Exception:
        return _JSON_INVALID


def _cn_market_open(now: datetime) -> bool:
    """A-share trading day 09:30-16:30 Asia/Shanghai (CN_HOLIDAYS
    excluded): A/HK (and JP/KR/TW) sessions have started, so an empty
    intraday payload is suspicious rather than pre-open. NOTE: HK has
    its own calendar (it trades on some CN holidays) — this is the
    A-share rule, used as the shared proxy as before."""
    mins = now.hour * 60 + now.minute
    return _is_cn_trading_day(now.date()) and 9 * 60 + 30 <= mins <= 16 * 60 + 30


def _validate_upstream_payload(url: str, resp, now: Optional[datetime] = None):
    """(ok, err) for one HTTP-200 upstream response, judged per interface.

    Success means the response carries the data the caller asked for.
    Eastmoney's soft throttling answers 200 with an empty body or null
    data — that is a failure here even though HTTP succeeded.
    Legitimately-empty answers stay success: fund search / code suggest
    with no hits, lsjz pages past the end of NAV history, intraday
    trends outside the relevant market session (pre-open), F10 pages
    whose industry field is simply absent, jjcc pages of funds with no
    stock holdings (the disclosure page itself is the data).
    `now` is Asia/Shanghai-aware and injectable for tests. Never raises:
    on any validator error the old rule applies (non-empty = success),
    so statistics can never break a data call.
    """
    try:
        key = _classify_source(url)
        now = now or datetime.now(CN_TZ)
        body = resp.content or b""
        if not body.strip():
            return False, _EMPTY_PAYLOAD_ERR
        text = resp.text or ""
        if key == "em_search":
            data = _resp_json(resp)
            if data is _JSON_INVALID:
                return False, _BAD_JSON_ERR
            if isinstance(data, dict) and isinstance(data.get("Datas"), list):
                return True, None  # empty list = legitimate no-hit search
            return False, _EMPTY_PAYLOAD_ERR
        if key == "em_nav":
            data = _resp_json(resp)
            if data is _JSON_INVALID:
                return False, _BAD_JSON_ERR
            items = ((data or {}).get("Data") or {}).get("LSJZList") \
                if isinstance(data, dict) else None
            if isinstance(items, list) and items:
                return True, None
            page = parse_qs(urlparse(url).query).get("pageIndex", ["1"])[0]
            if isinstance(items, list) and str(page) != "1":
                return True, None  # past the end of NAV history
            return False, _EMPTY_PAYLOAD_ERR
        if key == "em_holdings":
            m = re.search(r'content:"(.*)"\s*[,}]', text, re.S)
            if (m and m.group(1).strip()) or "<table" in text:
                return True, None  # disclosure page answered (rows may be 0)
            return False, _EMPTY_PAYLOAD_ERR
        if key == "em_pingzhong":
            if any(s in text for s in ("Data_assetAllocation", "stockCodesNew",
                                       "Data_netWorthTrend", "Data_grandTotal")):
                return True, None
            return False, _EMPTY_PAYLOAD_ERR
        if key == "em_trends":
            data = _resp_json(resp)
            if data is _JSON_INVALID or not isinstance(data, dict):
                return False, _BAD_JSON_ERR
            node = data.get("data")
            trends = node.get("trends") if isinstance(node, dict) else None
            if isinstance(trends, list) and trends:
                return True, None
            secid = parse_qs(urlparse(url).query).get("secid", [""])[0]
            if secid.split(".", 1)[0] in ("105", "106", "107"):
                if us_session(now.astimezone(ET_TZ)) == "trading":
                    return False, _EMPTY_PAYLOAD_ERR
            elif _cn_market_open(now):
                return False, _EMPTY_PAYLOAD_ERR
            return True, None  # pre-open / off-session: empty is normal
        if key == "em_ulist":
            data = _resp_json(resp)
            if data is _JSON_INVALID:
                return False, _BAD_JSON_ERR
            diff = ((data or {}).get("data") or {}).get("diff") \
                if isinstance(data, dict) else None
            if isinstance(diff, list) and diff:
                return True, None
            return False, _EMPTY_PAYLOAD_ERR
        if key == "twse":
            # TWSE/TPEx daily file is a JSON list of rows; an empty list
            # (or non-JSON) means no data published, not a success.
            data = _resp_json(resp)
            if data is _JSON_INVALID or not isinstance(data, list):
                return False, _BAD_JSON_ERR
            if data:
                return True, None
            return False, _EMPTY_PAYLOAD_ERR
        if key == "em_f10":
            data = _resp_json(resp)
            if data is _JSON_INVALID:
                return False, _BAD_JSON_ERR
            if isinstance(data, dict) and "jbzl" in data:
                return True, None  # industry field may legitimately be absent
            return False, _EMPTY_PAYLOAD_ERR
        if key in ("em_kline", "em_kline_his"):
            data = _resp_json(resp)
            if data is _JSON_INVALID:
                return False, _BAD_JSON_ERR
            klines = ((data or {}).get("data") or {}).get("klines") \
                if isinstance(data, dict) else None
            if isinstance(klines, list) and klines:
                return True, None
            return False, _EMPTY_PAYLOAD_ERR
        if key == "em_sector_flow":
            data = _resp_json(resp)
            if data is _JSON_INVALID:
                return False, _BAD_JSON_ERR
            diff = ((data or {}).get("data") or {}).get("diff") \
                if isinstance(data, dict) else None
            if isinstance(diff, list) and diff:
                return True, None
            return False, _EMPTY_PAYLOAD_ERR
        if key in ("tx_sector_flow", "tx_stock_flow"):
            data = _resp_json(resp)
            if data is _JSON_INVALID or not isinstance(data, dict):
                return False, _BAD_JSON_ERR
            if data.get("code") != 0:
                return False, (f"tencent rank code={data.get('code')} "
                               f"{data.get('msg') or ''}").strip()
            node = data.get("data")
            rows = node.get("rank_list") if isinstance(node, dict) else None
            if isinstance(rows, list) and rows:
                return True, None
            return False, _EMPTY_PAYLOAD_ERR
        if key == "em_rank":
            if "allRecords" in text:
                return True, None
            return False, _EMPTY_PAYLOAD_ERR
        if key == "em_suggest":
            data = _resp_json(resp)
            if data is _JSON_INVALID:
                return False, _BAD_JSON_ERR
            if isinstance(data, dict) and "QuotationCodeTable" in data:
                return True, None  # Data may be empty = no match
            return False, _EMPTY_PAYLOAD_ERR
        if key == "sina":
            if any(s.strip() for s in re.findall(r'hq_str_\w+="([^"]*)"', text)):
                return True, None
            return False, _EMPTY_PAYLOAD_ERR
        if key == "yahoo_nav":
            data = _resp_json(resp)
            if data is _JSON_INVALID:
                return False, _BAD_JSON_ERR
            if "/v1/finance/search" in url:
                if isinstance(data, dict) and isinstance(data.get("quotes"), list):
                    return True, None  # empty list = legitimate no match
                return False, _EMPTY_PAYLOAD_ERR
            chart = (data or {}).get("chart") if isinstance(data, dict) else None
            result = chart.get("result") if isinstance(chart, dict) else None
            if isinstance(result, list) and result:
                return True, None
            return False, _EMPTY_PAYLOAD_ERR
        if key == "yahoo_quotes":
            data = _resp_json(resp)
            if data is _JSON_INVALID:
                return False, _BAD_JSON_ERR
            chart = (data or {}).get("chart") if isinstance(data, dict) else None
            result = chart.get("result") if isinstance(chart, dict) else None
            if isinstance(result, list) and result:
                return True, None
            return False, _EMPTY_PAYLOAD_ERR
        if key == "yahoo_trends":
            data = _resp_json(resp)
            if data is _JSON_INVALID or not isinstance(data, dict):
                return False, _BAD_JSON_ERR
            chart = data.get("chart")
            if not isinstance(chart, dict):
                return False, _EMPTY_PAYLOAD_ERR
            result = chart.get("result")
            if isinstance(result, list) and result and (result[0].get("timestamp") or []):
                return True, None
            if urlparse(url).path.endswith((".SS", ".SZ", ".HK")):
                if _cn_market_open(now):
                    return False, _EMPTY_PAYLOAD_ERR
            elif us_session(now.astimezone(ET_TZ)) == "trading":
                return False, _EMPTY_PAYLOAD_ERR
            return True, None  # off-session: no points yet is normal
        if key == "tencent":
            data = _resp_json(resp)
            if data is _JSON_INVALID:
                return False, _BAD_JSON_ERR
            node = (data or {}).get("data") if isinstance(data, dict) else None
            if "fqkline" in url:  # 日线兜底：data 下按 symbol 分节点
                if isinstance(node, dict) and node:
                    return True, None
                return False, _EMPTY_PAYLOAD_ERR
            code = parse_qs(urlparse(url).query).get("code", [""])[0]
            if isinstance(node, dict) and isinstance(node.get(code), dict):
                return True, None  # rows<10 (US placeholder) judged by caller
            return False, _EMPTY_PAYLOAD_ERR
        if key in ("fuyao_nav", "fuyao_holdings", "fuyao_asset",
                   "fuyao_kline", "fuyao_snapshot", "fuyao_industry"):
            data = _resp_json(resp)
            if data is _JSON_INVALID or not isinstance(data, dict):
                return False, _BAD_JSON_ERR
            if data.get("code") != 0:
                return False, f"fuyao code={data.get('code')} {data.get('message') or ''}".strip()
            node = data.get("data")
            if not isinstance(node, dict):
                return False, _EMPTY_PAYLOAD_ERR
            items = node.get("item")
            if key == "fuyao_holdings":
                # item may legitimately be [] (fund holds no stocks)
                if isinstance(items, list):
                    return True, None
                return False, _EMPTY_PAYLOAD_ERR
            if isinstance(items, list) and items:
                return True, None
            return False, _EMPTY_PAYLOAD_ERR
        if key == "overseas_holdings":
            # JSONP xxx({...}): Code "1" + Data list. An empty Data list
            # is a legitimate answer (no disclosure for that quarter-end);
            # the caller then tries an older quarter-end.
            data = _parse_jsonp(text)
            if not isinstance(data, dict):
                return False, _BAD_JSON_ERR
            if data.get("Code") != "1" or not isinstance(data.get("Data"), list):
                return False, _EMPTY_PAYLOAD_ERR
            return True, None
        if key == "sse_shares":
            data = _resp_json(resp)
            if data is _JSON_INVALID or not isinstance(data, dict):
                return False, _BAD_JSON_ERR
            if isinstance(data.get("result"), list):
                return True, None  # empty list = that date not published yet
            return False, _EMPTY_PAYLOAD_ERR
        if key == "szse_shares":
            if body[:2] == b"PK":  # xlsx zip
                return True, None
            return False, _BAD_JSON_ERR
        if key == "sina_kline":
            if "=(" in text and "(null)" not in text:
                return True, None
            return False, _EMPTY_PAYLOAD_ERR
        if key == "ths_bk":
            if "quotebridge_v6_line_bk_" in text and ('"name"' in text
                                                     or '"data"' in text):
                return True, None
            return False, _EMPTY_PAYLOAD_ERR
        if key == "ths_f10_concept":
            if 'clid="' in text:
                return True, None
            return False, _EMPTY_PAYLOAD_ERR
        if key == "sina_sector":
            data = _resp_json(resp)
            if data is _JSON_INVALID or not isinstance(data, list):
                return False, _BAD_JSON_ERR
            if data:
                return True, None
            return False, _EMPTY_PAYLOAD_ERR
        # em_jbgk / ipapi / other: the page may legitimately lack the
        # field being looked for; any non-empty body means it answered.
        return True, None
    except Exception:
        return True, None


def _data_flow_ok() -> bool:
    """False only when every critical data path looks blocked (registry
    judgement, unchanged口径: 10min window, zero successes + >=5 fails,
    or >=3 fails with one critical source failing >=3 in a row)."""
    return _upstream_manager.data_flow_ok()


# Customer-facing service status (v1.4.9): the three business names a
# ---------------------------------------------------------------- shared HTTP client (perf tier 1)
# One global AsyncClient: TLS/TCP connections are reused across the many
# small upstream calls a cold compute makes (previously one client per
# call). Limits bound total/keepalive connections; per-request timeouts
# still apply per call below.
_shared_http_client: Optional[httpx.AsyncClient] = None
_upstream_sem = asyncio.Semaphore(_UPSTREAM_MAX_CONC)
_upstream_breaker = _upstream_manager.breaker  # 同一 dict 对象（兼容旧引用）


def _http_client() -> httpx.AsyncClient:
    """Lazily-created shared client (also the seam tests patch)."""
    global _shared_http_client
    if _shared_http_client is None:
        _shared_http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(15.0), follow_redirects=True,
            limits=httpx.Limits(max_connections=40, max_keepalive_connections=20))
    return _shared_http_client


async def _close_http_client() -> None:
    global _shared_http_client
    if _shared_http_client is not None:
        try:
            await _shared_http_client.aclose()
        except Exception:
            pass
        _shared_http_client = None


# Per-source timeout caps / breaker params: upstream_registry.SPECS.
_UPSTREAM_TIMEOUT_CAPS = {spec.key: spec.timeout_cap
                          for spec in _upstream_reg.SPECS}


def _breaker_open(key: str) -> bool:
    return _upstream_manager.breaker_open(key)


def _breaker_note(key: str, ok: bool) -> None:
    _upstream_manager.note_breaker(key, ok)


# ---------------------------------------------------------------- singleflight (perf tier 1)
# One in-flight compute per key; concurrent waiters share the result.
# A failed compute releases the key immediately (never a permanent block).
_flight_tasks: dict = {}


async def _singleflight(key: str, factory):
    t = _flight_tasks.get(key)
    if t is None or t.done():
        t = asyncio.create_task(factory())
        _flight_tasks[key] = t
        t.add_done_callback(
            lambda _: _flight_tasks.pop(key, None)
            if _flight_tasks.get(key) is t else None)
    return await asyncio.shield(t)


async def upstream_get(url: str, referer: Optional[str] = None, timeout: float = 10,
                       headers: Optional[dict] = None) -> httpx.Response:
    """唯一上游 GET 入口：先经统一管理放行（静默/熔断快速失败，预算/
    并发排队 pacing），再发请求并记账（健康/熔断/降速/静默试探）。
    被抑制时抛 UpstreamSuppressed（RuntimeError 子类），不记失败、
    不延长熔断，调用方按既有兜底链处理。"""
    hdrs = {"User-Agent": UA}
    if referer:
        hdrs["Referer"] = referer
    if headers:
        hdrs.update(headers)
    key = _classify_source(url)
    eff_timeout = min(timeout, _UPSTREAM_TIMEOUT_CAPS.get(key, 15))
    ticket = await _upstream_manager.acquire(key, url)
    try:
        resp = None
        for attempt in (0, 1):
            try:
                async with _upstream_sem:
                    resp = await _http_client().get(url, headers=hdrs, timeout=eff_timeout)
                    resp.raise_for_status()
                break
            except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                # Transient connect failure only: one retry with backoff,
                # then record once (a slow/read timeout is never retried).
                if attempt == 0:
                    await asyncio.sleep(_UPSTREAM_RETRY_BACKOFF)
                    continue
                _upstream_manager.record(
                    key, False, f"{type(e).__name__}: {e}", ticket)
                log_error("upstream", f"{url.split('?')[0]} -> {type(e).__name__}: {e}")
                raise
            except Exception as e:
                _upstream_manager.record(
                    key, False, f"{type(e).__name__}: {e}", ticket)
                # Single choke point for upstream failures -> admin 系统状态
                # error log (deduped inside log_error, so expected fallbacks
                # like trends2 throttling don't flood it).
                log_error("upstream", f"{url.split('?')[0]} -> {type(e).__name__}: {e}")
                raise
        # HTTP succeeded; the payload still has to carry data. A 200 with an
        # empty/throttled payload records as failure for the 上游接口 page
        # and the 数据流异常 judgement, but the response is returned
        # unchanged — callers already handle empty payloads.
        ok, err = _validate_upstream_payload(url, resp)
        _upstream_manager.record(key, ok, err, ticket)
        if not ok:
            log_error("upstream", f"{url.split('?')[0]} -> {err}")
        return resp
    finally:
        _upstream_manager.release(ticket)


def _is_fund_entry(d: dict) -> bool:
    """FundSearchAPI also returns stocks; funds have CATEGORY 700, Hong Kong
    MRF funds （互认基金， e.g. 968061) have CATEGORY 780 (verified 2026-11-23)."""
    cat = d.get("CATEGORY")
    if cat is not None:
        return str(cat) in ("700", "780")
    return d.get("FundBaseInfo") is not None


# Fund-search fallback (2026-11-25): Eastmoney's full fund-code list
# (fundcode_search.js, ~28k rows: [code, pinyin-abbr, name, type,
# pinyin-full]). Served from memory for 24h after one download, so a
# fundsuggest outage costs one 3MB fetch, not one per search.
_FUNDCODE_CACHE: dict = {"rows": None, "fetched_at": 0.0}
_FUNDCODE_TTL = 86400


async def _fetch_fundcode_list() -> list:
    """All-fund [code, abbr, name, pinyin-full] rows from fundcode_search.js
    (memory-cached). [] when the list cannot be fetched and no stale
    in-memory copy exists."""
    if _FUNDCODE_CACHE["rows"] is not None and \
            time.time() - _FUNDCODE_CACHE["fetched_at"] < _FUNDCODE_TTL:
        return _FUNDCODE_CACHE["rows"]
    try:
        resp = await upstream_get(
            "https://fund.eastmoney.com/js/fundcode_search.js", timeout=30)
        m = re.search(r"var r = (\[.*\]);", resp.text, re.S)
        rows = await asyncio.to_thread(json.loads, m.group(1)) if m else []
        rows = [[r[0], r[1], r[2], r[4]] for r in rows
                if isinstance(r, list) and len(r) > 4 and r[0] and r[2]]
    except Exception:
        rows = []
    if rows:
        _FUNDCODE_CACHE.update(rows=rows, fetched_at=time.time())
        return rows
    return _FUNDCODE_CACHE["rows"] or []


def _match_fundcode(rows: list, q: str) -> list:
    """Top-20 {code, name} matches from the fund-code list: code prefix
    first, then name/pinyin substring (case-insensitive). The list is
    fund-only, so no category filter is needed."""
    qu = q.strip().upper()
    if not qu:
        return []
    out, seen = [], set()
    for code, _abbr, name, _full in rows:
        if code.startswith(qu) and code not in seen:
            out.append({"code": code, "name": name})
            seen.add(code)
        if len(out) >= 20:
            return out
    for code, abbr, name, full in rows:
        if code in seen:
            continue
        if qu in name or qu in (abbr or "") or qu in (full or ""):
            out.append({"code": code, "name": name})
            seen.add(code)
        if len(out) >= 20:
            return out
    return out


@app.get("/api/search")
async def search(q: str, session: Optional[str] = Cookie(default=None)):
    current_user_id(session)
    q = q.strip()
    if not q:
        return {"results": []}
    from urllib.parse import quote
    try:
        resp = await upstream_get(f"https://fundsuggest.eastmoney.com/FundSearch/api/FundSearchAPI.ashx?m=1&key={quote(q)}")
        data = resp.json()
        results = [{"code": d.get("CODE"), "name": d.get("NAME")} for d in data.get("Datas", []) if d.get("CODE") and _is_fund_entry(d)]
        return {"results": results[:20]}
    except Exception:
        # fundsuggest down -> fund-code list fallback. An empty list is
        # the honest degraded answer; search never 500s on an outage.
        rows = await _fetch_fundcode_list()
        return {"results": _match_fundcode(rows, q), "fallback": True}


_ftype_memo: dict = {}  # fund code -> (ftype, fetched_at); fresh only, 3600s


async def fetch_fund_type(code: str) -> Optional[str]:
    """Fund type string (e.g. "QDII-混合偏股", "混合型-偏股", "债券型-长债")
    from Eastmoney FundSearchAPI FundBaseInfo.FTYPE, DB-cached 30d.
    Returns None when unknown (upstream failure and no cache)."""
    memo = _ftype_memo.get(code)
    if memo and time.time() - memo[1] < _FTYPE_MEMO_TTL:
        return memo[0]
    with db() as conn:
        row = conn.execute("SELECT * FROM fund_type_cache WHERE fund_code=?", (code,)).fetchone()
    if row and time.time() - row["fetched_at"] < FUND_TYPE_TTL:
        _ftype_memo[code] = (row["ftype"], time.time())
        return row["ftype"]
    try:
        from urllib.parse import quote
        resp = await upstream_get(
            f"https://fundsuggest.eastmoney.com/FundSearch/api/FundSearchAPI.ashx?m=1&key={quote(code)}")
        ftype = None
        for d in resp.json().get("Datas", []):
            if d.get("CODE") == code and _is_fund_entry(d):
                ftype = (d.get("FundBaseInfo") or {}).get("FTYPE")
                if not ftype and str(d.get("CATEGORY")) == "780":
                    ftype = "香港互认基金"  # MRF: FundBaseInfo is null upstream
                break
        if ftype:
            with db() as conn:
                conn.execute(
                    "INSERT INTO fund_type_cache(fund_code, ftype, fetched_at) VALUES(?,?,?) "
                    "ON CONFLICT(fund_code) DO UPDATE SET ftype=excluded.ftype, fetched_at=excluded.fetched_at",
                    (code, ftype, time.time()))
            _ftype_memo[code] = (ftype, time.time())
            _memo_invalidate("ftype", code)
            return ftype
    except Exception:
        pass
    return row["ftype"] if row else None


def _nav_from_row(row) -> dict:
    keys = row.keys()
    return {
        "nav_date": row["nav_date"], "dwjz": row["dwjz"], "jzzzl": row["jzzzl"],
        "prev_nav_date": row["prev_nav_date"] if "prev_nav_date" in keys else None,
        "prev_dwjz": row["prev_dwjz"] if "prev_dwjz" in keys else None,
        "prev_jzzzl": row["prev_jzzzl"] if "prev_jzzzl" in keys else None,
    }


# Hong Kong MRF funds （互认基金， 968/969xxx): Eastmoney lsjz returns an
# empty list for them, so NAV comes from Yahoo Finance daily closes
# (verified 2026-11-23: 968061 ISIN HK0000555752 -> 0P0001IVWZ.HK,
# 2026-11-19 close 18.38 CNH, matching other apps). Yahoo search by fund
# code returns nothing and by Chinese name HTTP 400; search by ISIN is
# exact. ISIN sources tried in order: Eastmoney F10 jbgk page, cifm fund
# page (neither exposed an ISIN when checked 2026-11-23 — kept as cheap
# future-proof attempts), then the seed map below (from JPM factsheets).
# Resolution result cached in mrf_symbol_map: success permanently,
# failure 1 day.
# 2026-12-02: Yahoo/Morningstar lagged a day (968061 12-01 NAV published
# but Yahoo still showed 11-30), so fetch_mrf_nav now takes fuyao as a
# second source and keeps whichever nav_date is newer.
MRF_ISIN_SEED = {"968061": "HK0000555752", "968062": "HK0000555760",
                 "968063": "HK0000555778"}
MRF_YAHOO_SEED = {"968061": "0P0001IVWZ.HK", "968062": "0P0001IVX0.HK"}
MRF_FAIL_TTL = 86400  # seconds
_ISIN_RE = re.compile(r"HK\d{10}")


def _is_mrf_code(code: str) -> bool:
    return code[:3] in ("968", "969")


async def _yahoo_search_symbol(query: str, require_hk: bool = True) -> Optional[str]:
    """First Yahoo MUTUALFUND quote for the query. Code/name searches
    require a .HK symbol (Hong Kong listing); ISIN searches are exact
    (unique identifier) and accept any listing — e.g. 968063's ISIN
    resolves to 0P0001IVX1 on OTC Markets without a .HK suffix."""
    if not query:
        return None
    try:
        from urllib.parse import quote
        resp = await upstream_get(
            f"https://query2.finance.yahoo.com/v1/finance/search?q={quote(query)}&quotesCount=10",
            timeout=15)
        for x in resp.json().get("quotes", []):
            sym = x.get("symbol") or ""
            if x.get("quoteType") == "MUTUALFUND" and (sym.endswith(".HK") or not require_hk):
                return sym
    except Exception:
        pass
    return None


async def _fetch_mrf_isin(code: str) -> Optional[str]:
    """Best-effort ISIN lookup for an MRF fund code: Eastmoney F10 jbgk
    page, then the cifm fund page. Both are server-rendered but carried
    no ISIN when checked 2026-11-23; kept so resolution starts working
    if either page adds one."""
    for url, referer in (
        (f"https://fundf10.eastmoney.com/jbgk_{code}.html",
         "https://fundf10.eastmoney.com/"),
        (f"https://www.cifm.com/fund/{code}/", None),
    ):
        try:
            resp = await upstream_get(url, referer=referer, timeout=10)
            m = _ISIN_RE.search(resp.text)
            if m:
                return m.group(0)
        except Exception:
            pass
    return None


async def resolve_mrf_symbol(code: str, name: str = "") -> Optional[str]:
    with db() as conn:
        row = conn.execute(
            "SELECT isin, yahoo_symbol, resolved_at FROM mrf_symbol_map WHERE fund_code=?",
            (code,)).fetchone()
    if row:
        if row["yahoo_symbol"]:
            return row["yahoo_symbol"]
        if time.time() - row["resolved_at"] < MRF_FAIL_TTL:
            return None
    isin = (row["isin"] if row else None) or await _fetch_mrf_isin(code) \
        or MRF_ISIN_SEED.get(code)
    symbol = None
    if isin:
        symbol = await _yahoo_search_symbol(isin, require_hk=False)
    if not symbol:
        symbol = MRF_YAHOO_SEED.get(code)
    if not symbol:
        symbol = await _yahoo_search_symbol(code)
    if not symbol and name:
        symbol = await _yahoo_search_symbol(name)
    with db() as conn:
        conn.execute(
            "INSERT INTO mrf_symbol_map(fund_code, isin, yahoo_symbol, resolved_at) VALUES(?,?,?,?) "
            "ON CONFLICT(fund_code) DO UPDATE SET isin=excluded.isin, "
            "yahoo_symbol=excluded.yahoo_symbol, resolved_at=excluded.resolved_at",
            (code, isin, symbol, time.time()))
    return symbol


def _write_nav_cache(code: str, nav: dict) -> None:
    """Upsert one nav_cache row (same columns as fetch_nav)."""
    with db() as conn:
        conn.execute(
            "INSERT INTO nav_cache(fund_code, nav_date, dwjz, jzzzl, prev_nav_date, prev_dwjz, prev_jzzzl, fetched_at) "
            "VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(fund_code) DO UPDATE SET nav_date=excluded.nav_date, dwjz=excluded.dwjz, jzzzl=excluded.jzzzl, "
            "prev_nav_date=excluded.prev_nav_date, prev_dwjz=excluded.prev_dwjz, prev_jzzzl=excluded.prev_jzzzl, "
            "fetched_at=excluded.fetched_at",
            (code, nav["nav_date"], nav["dwjz"], nav["jzzzl"],
             nav["prev_nav_date"], nav["prev_dwjz"], nav["prev_jzzzl"], time.time()),
        )


async def _fetch_mrf_nav_yahoo(code: str, name: str = "") -> Optional[dict]:
    """MRF NAV from Yahoo daily closes. None on any failure (no symbol,
    HTTP error, too few points)."""
    try:
        symbol = await resolve_mrf_symbol(code, name)
        if not symbol:
            return None
        resp = await upstream_get(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=1mo&interval=1d",
            timeout=15)
        result = resp.json()["chart"]["result"][0]
        closes = result["indicators"]["quote"][0]["close"]
        pts = [(datetime.fromtimestamp(t, CN_TZ).strftime("%Y-%m-%d"), float(c))
               for t, c in zip(result["timestamp"], closes) if c is not None]
        if len(pts) < 2:
            return None
        (prev_date, prev_close), (nav_date, close) = pts[-2], pts[-1]
        prev_jzzzl = (round((prev_close - pts[-3][1]) / pts[-3][1] * 100, 2)
                      if len(pts) >= 3 and pts[-3][1] else None)
        return {
            "nav_date": nav_date, "dwjz": round(close, 4),
            "jzzzl": round((close - prev_close) / prev_close * 100, 2) if prev_close else 0.0,
            "prev_nav_date": prev_date, "prev_dwjz": round(prev_close, 4),
            "prev_jzzzl": prev_jzzzl,
        }
    except Exception:
        return None


async def fetch_mrf_nav(code: str, name: str = "") -> dict:
    """NAV for an MRF fund: Yahoo daily closes first, fuyao second.
    Yahoo/Morningstar lagged a day on 2026-12-02 (968061 12-01 NAV was
    published but Yahoo still showed 11-30), so when Yahoo fails or its
    latest date is no newer than the cached NAV, fuyao is consulted and
    whichever source has the newer nav_date wins. A lagging source never
    overwrites a newer cached NAV. Same return shape and nav_cache
    (TTL 600s) as fetch_nav. Raises HTTPException(502) when no source
    works; the caller renders empty NAV fields then."""
    with db() as conn:
        row = conn.execute("SELECT * FROM nav_cache WHERE fund_code=?", (code,)).fetchone()
    if row and time.time() - row["fetched_at"] < NAV_TTL and _nav_from_row(row)["prev_dwjz"] is not None:
        return {**_nav_from_row(row), "stale": False}
    cached = _nav_from_row(row) if row else None
    yahoo_nav = await _fetch_mrf_nav_yahoo(code, name)
    fuyao_nav = None
    if FUYAO_ENABLED and (yahoo_nav is None or (
            cached is not None
            and (yahoo_nav.get("nav_date") or "") <= (cached.get("nav_date") or ""))):
        fuyao_nav = await fetch_nav_fuyao(code)
    live = yahoo_nav is not None or fuyao_nav is not None
    candidates = [n for n in (yahoo_nav, fuyao_nav, cached) if n and n.get("dwjz")]
    if not candidates:
        if row:
            return {**_nav_from_row(row), "stale": True}
        raise HTTPException(502, f"净值数据暂时不可用（{code}）")
    best = max(candidates, key=lambda n: n.get("nav_date") or "")
    if not live:
        # Both sources failed and the winner is the cached row: serve it
        # stale without refreshing fetched_at, so the next call retries.
        return {**best, "stale": True}
    _write_nav_cache(code, best)
    return {**best, "stale": False}


# ------------------------------------------------- fuyao fallback (v1.4.7)
# Tonghuashun official API as an independent fallback for NAV / holdings /
# stock position (v1.4.7) plus A-share daily closes / A-share snapshot /
# fund industry allocation (v1.4.8). Eastmoney stays primary; these run
# only when the
# Eastmoney call failed or returned no data, and only when FUYAO_API_KEY
# is configured. All calls go through upstream_get (stats + payload
# validation); the key travels in the X-api-key header, never in URLs.
async def _fuyao_get(path: str) -> dict:
    resp = await upstream_get(FUYAO_BASE + path,
                              headers={"X-api-key": FUYAO_API_KEY})
    data = resp.json()
    if not isinstance(data, dict) or data.get("code") != 0:
        raise ValueError(f"fuyao error: {(data or {}).get('message')}")
    return data.get("data") or {}


def _fuyao_date(ms) -> Optional[str]:
    try:
        return datetime.fromtimestamp(float(ms) / 1000, tz=CN_TZ).strftime("%Y-%m-%d")
    except Exception:
        return None


async def fetch_nav_fuyao(code: str) -> Optional[dict]:
    """NAV dict (same shape as fetch_nav's lsjz result) from fuyao.
    Fuyao returns unit NAVs only (no change%), so jzzzl is computed from
    consecutive NAVs. None on any failure."""
    try:
        node = await _fuyao_get(
            f"/api/fund/performance/nav?thscode={code}.OF&range=month&nav_type=unit")
        items = [it for it in (node.get("item") or [])
                 if isinstance(it, dict) and it.get("unit_nav") is not None]
        items.sort(key=lambda it: it.get("nav_date") or 0)
        if not items:
            return None
        last = items[-1]
        prev = items[-2] if len(items) > 1 else None
        prev2 = items[-3] if len(items) > 2 else None
        dwjz = float(last["unit_nav"])
        prev_dwjz = float(prev["unit_nav"]) if prev else None
        prev2_dwjz = float(prev2["unit_nav"]) if prev2 else None

        def _chg(cur, base):
            return round((cur / base - 1) * 100, 2) if cur and base else 0.0

        return {
            "nav_date": _fuyao_date(last.get("nav_date")), "dwjz": dwjz,
            "jzzzl": _chg(dwjz, prev_dwjz),
            "prev_nav_date": _fuyao_date(prev.get("nav_date")) if prev else None,
            "prev_dwjz": prev_dwjz,
            "prev_jzzzl": _chg(prev_dwjz, prev2_dwjz) if prev else None,
        }
    except Exception:
        return None


async def fetch_nav_history_fuyao(code: str, days: int) -> list:
    """[(date, jzzzl)] newest first from fuyao (range=year), change%
    computed from consecutive unit NAVs. [] on failure."""
    try:
        node = await _fuyao_get(
            f"/api/fund/performance/nav?thscode={code}.OF&range=year&nav_type=unit")
        items = [it for it in (node.get("item") or [])
                 if isinstance(it, dict) and it.get("unit_nav") is not None]
        items.sort(key=lambda it: it.get("nav_date") or 0)
        rows = []
        for i in range(1, len(items)):
            cur, base = float(items[i]["unit_nav"]), float(items[i - 1]["unit_nav"])
            if base:
                rows.append((_fuyao_date(items[i].get("nav_date")),
                             round((cur / base - 1) * 100, 2)))
        return rows[::-1][:days]
    except Exception:
        return []


def _fuyao_holding_code(item: dict) -> Optional[str]:
    """Map a fuyao holding item to the internal holding-code format used
    by the jjcc parser (A: 6-digit, HK: 5-digit, US: ticker, others bare)."""
    ticker = str(item.get("ticker") or "").strip()
    thscode = str(item.get("thscode") or "").strip()
    if not ticker and "." in thscode:
        ticker = thscode.split(".", 1)[0]
    if not ticker:
        return None
    suffix = thscode.rsplit(".", 1)[-1].upper() if "." in thscode else ""
    if suffix == "HK" and ticker.isdigit():
        return ticker.zfill(5)
    if ticker.isalpha():
        return ticker.upper()  # US ticker
    return ticker


async def _fuyao_holdings_raw(code: str):
    """(parsed holdings dict, stock_ratio_pct|None) from fuyao, or
    (None, None) on failure. Parsed dict matches parse_holdings output."""
    try:
        node = await _fuyao_get(f"/api/fund/portfolio/holdings?thscode={code}.OF")
        items = [it for it in (node.get("item") or []) if isinstance(it, dict)]
        items.sort(key=lambda it: it.get("investment_rank")
                   if isinstance(it.get("investment_rank"), (int, float)) else 999)
        holdings = []
        for it in items:
            hcode = _fuyao_holding_code(it)
            try:
                weight = float(it.get("hold_ratio"))
            except (TypeError, ValueError):
                continue
            if hcode:
                holdings.append({"code": hcode,
                                 "name": str(it.get("stock_name") or "").strip(),
                                 "weight": weight})
        report_date = _fuyao_date(items[0].get("end_date_ms")) if items else None
        label = None
        if report_date:
            y, m = int(report_date[:4]), int(report_date[5:7])
            label = f"{y}年{(m - 1) // 3 + 1}季度"
        ratio = node.get("stock_ratio_pct")
        return ({"holdings": holdings[:10], "report_label": label,
                 "report_date": report_date},
                float(ratio) if isinstance(ratio, (int, float)) else None)
    except Exception:
        return None, None


async def fetch_stock_position_fuyao(code: str) -> Optional[float]:
    """Stock position % from fuyao: holdings endpoint's stock_ratio_pct
    first (same disclosure as the holdings), then asset-allocation."""
    _parsed, ratio = await _fuyao_holdings_raw(code)
    if ratio is not None:
        return ratio
    try:
        node = await _fuyao_get(f"/api/fund/portfolio/asset-allocation?thscode={code}.OF")
        items = [it for it in (node.get("item") or []) if isinstance(it, dict)]
        for it in items:
            v = it.get("stock_ratio_pct")
            if isinstance(v, (int, float)):
                return float(v)
    except Exception:
        pass
    return None


def _fuyao_thscode(secid: str) -> Optional[str]:
    """Fuyao thscode for an A-share Eastmoney secid ("1.600519" ->
    "600519.SH", "0.000001" -> "000001.SZ"). None for anything else
    (HK/US/JP/KR/TW, indices, BJ 4/8/92 codes): fuyao has no fallback
    for those markets."""
    prefix, _, code = (secid or "").partition(".")
    if not re.fullmatch(r"\d{6}", code):
        return None
    if prefix == "1":
        return f"{code}.SH"
    if prefix == "0" and not (code.startswith("92") or code[0] in "48"):
        return f"{code}.SZ"
    return None


async def fetch_daily_closes_fuyao(secid: str) -> dict:
    """{date: close} A-share daily closes from fuyao (v1.4.8 fallback
    for the Eastmoney kline API; same forward-adjusted basis, fqt=1).
    {} for non-A-share secids or on any failure."""
    thscode = _fuyao_thscode(secid)
    if not thscode:
        return {}
    try:
        end = datetime.now(CN_TZ)
        start = end - timedelta(days=240)
        node = await _fuyao_get(
            f"/api/a-share/prices/historical?thscode={thscode}&interval=1d"
            f"&adjust=forward&start={int(start.timestamp() * 1000)}"
            f"&end={int(end.timestamp() * 1000)}")
        out = {}
        for it in node.get("item") or []:
            if not isinstance(it, dict):
                continue
            d = _fuyao_date(it.get("date_ms"))
            try:
                c = float(it.get("close_price"))
            except (TypeError, ValueError):
                continue
            if d and c > 0:
                out[d] = c
        return out
    except Exception:
        return {}


async def fetch_snapshot_fuyao(symbols: list[str]) -> dict:
    """A-share quotes from fuyao snapshot (v1.4.8 fallback when Sina
    produced nothing for these symbols). Takes Sina symbols (sh/sz +
    6 digits), returns {sina_symbol: quote} in the Sina quote shape.
    Fuyao items carry no stock name; name stays None (callers use the
    holding's own name). {} on failure."""
    ths_of = {}
    for s in symbols:
        m = re.fullmatch(r"(sh|sz)(\d{6})", s or "")
        if m:
            ths_of[f"{m.group(2)}.{'SH' if m.group(1) == 'sh' else 'SZ'}"] = s
    if not ths_of:
        return {}
    try:
        node = await _fuyao_get(
            "/api/a-share/prices/snapshot?thscodes=" + ",".join(ths_of))
        qtime = datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")
        out = {}
        for it in node.get("item") or []:
            if not isinstance(it, dict):
                continue
            sym = ths_of.get(str(it.get("thscode") or ""))
            if not sym:
                continue
            try:
                cur = float(it.get("last_price"))
                prev = float(it.get("prev_price"))
            except (TypeError, ValueError):
                continue
            if cur <= 0 and prev > 0:
                cur = prev  # pre-open: treat as prev close (0 change)
            if prev > 0 and cur > 0:
                chg = it.get("price_change_ratio_pct")
                out[sym] = {"name": None, "prev_close": prev, "current": cur,
                            "change_pct": float(chg) if isinstance(chg, (int, float))
                            else (cur - prev) / prev * 100,
                            "quote_time": qtime}
        return out
    except Exception:
        return {}


# Fuyao fund industry allocation is a quarterly disclosure; cache the
# derived sector in memory (success 1 day, failure 10 minutes).
_fuyao_ind_cache: dict = {}
_FUYAO_IND_TTL = 86400
_FUYAO_IND_FAIL_TTL = 600


async def fetch_industry_allocation_fuyao(code: str) -> Optional[dict]:
    """Sector dict from fuyao fund industry allocation (v1.4.8 fallback
    when per-stock F10 industries resolve nothing). Fund-level 口径：
    the largest industry of the newest report period that carries a
    non-zero ratio. share_pct is fuyao's ratio_pct (% of fund assets,
    A-share holdings only per fuyao); change_pct stays None — there is
    no per-stock mapping to weight a live change from. None on failure."""
    now = time.time()
    hit = _fuyao_ind_cache.get(code)
    if hit:
        ts, sector = hit
        if now - ts < (_FUYAO_IND_TTL if sector else _FUYAO_IND_FAIL_TTL):
            return sector
    sector = None
    try:
        node = await _fuyao_get(
            f"/api/fund/portfolio/industry-allocation?thscode={code}.OF")
        by_period: dict = {}
        for it in node.get("item") or []:
            if not isinstance(it, dict):
                continue
            try:
                ratio = float(it.get("ratio_pct"))
            except (TypeError, ValueError):
                continue
            name = str(it.get("industry_name") or "").strip()
            period = str(it.get("report_period") or "")
            if name and ratio > 0:
                by_period.setdefault(period, []).append((ratio, name))
        for period in sorted(by_period, reverse=True):
            ratio, name = max(by_period[period])
            sector = {"name": _short_industry(name),
                      "share_pct": round(ratio, 1), "change_pct": None}
            break
    except Exception:
        sector = None
    _fuyao_ind_cache[code] = (now, sector)
    return sector


async def fetch_nav(code: str, name: str = "") -> dict:
    if _is_mrf_code(code):  # MRF: Eastmoney lsjz is empty, use Yahoo
        return await fetch_mrf_nav(code, name)
    with db() as conn:
        row = conn.execute("SELECT * FROM nav_cache WHERE fund_code=?", (code,)).fetchone()
    # Cache rows from before v1.1.0 have NULL prev_* (migrated columns); treat as stale
    # so prev-day NAV gets backfilled immediately instead of waiting out the TTL.
    if row and time.time() - row["fetched_at"] < NAV_TTL and _nav_from_row(row)["prev_dwjz"] is not None:
        return {**_nav_from_row(row), "stale": False}
    try:
        resp = await upstream_get(
            f"https://api.fund.eastmoney.com/f10/lsjz?fundCode={code}&pageIndex=1&pageSize=2",
            referer=f"https://fund.eastmoney.com/f10/jjjz_{code}.html",
        )
        items = resp.json()["Data"]["LSJZList"]
        item = items[0]
        prev = items[1] if len(items) > 1 else None
        nav = {
            "nav_date": item["FSRQ"], "dwjz": float(item["DWJZ"]), "jzzzl": float(item["JZZZL"] or 0),
            "prev_nav_date": prev["FSRQ"] if prev else None,
            "prev_dwjz": float(prev["DWJZ"]) if prev else None,
            "prev_jzzzl": float(prev["JZZZL"] or 0) if prev else None,
        }
        with db() as conn:
            conn.execute(
                "INSERT INTO nav_cache(fund_code, nav_date, dwjz, jzzzl, prev_nav_date, prev_dwjz, prev_jzzzl, fetched_at) "
                "VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(fund_code) DO UPDATE SET nav_date=excluded.nav_date, dwjz=excluded.dwjz, jzzzl=excluded.jzzzl, "
                "prev_nav_date=excluded.prev_nav_date, prev_dwjz=excluded.prev_dwjz, prev_jzzzl=excluded.prev_jzzzl, "
                "fetched_at=excluded.fetched_at",
                (code, nav["nav_date"], nav["dwjz"], nav["jzzzl"],
                 nav["prev_nav_date"], nav["prev_dwjz"], nav["prev_jzzzl"], time.time()),
            )
        return {**nav, "stale": False}
    except Exception:
        # Eastmoney lsjz failed/empty -> fuyao fallback (v1.4.7), cached
        # the same way so the rest of the system can't tell the source.
        if FUYAO_ENABLED:
            nav = await fetch_nav_fuyao(code)
            if nav and nav["dwjz"]:
                with db() as conn:
                    conn.execute(
                        "INSERT INTO nav_cache(fund_code, nav_date, dwjz, jzzzl, prev_nav_date, prev_dwjz, prev_jzzzl, fetched_at) "
                        "VALUES(?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(fund_code) DO UPDATE SET nav_date=excluded.nav_date, dwjz=excluded.dwjz, jzzzl=excluded.jzzzl, "
                        "prev_nav_date=excluded.prev_nav_date, prev_dwjz=excluded.prev_dwjz, prev_jzzzl=excluded.prev_jzzzl, "
                        "fetched_at=excluded.fetched_at",
                        (code, nav["nav_date"], nav["dwjz"], nav["jzzzl"],
                         nav["prev_nav_date"], nav["prev_dwjz"], nav["prev_jzzzl"], time.time()),
                    )
                return {**nav, "stale": False}
        if row:
            return {**_nav_from_row(row), "stale": True}
        raise HTTPException(502, f"净值数据暂时不可用（{code}）")


class _TableParser(HTMLParser):
    """Collect table rows as lists of cell text."""

    def __init__(self):
        super().__init__()
        self.rows, self._row, self._cell = [], None, None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None:
            self._row.append("".join(self._cell).strip())
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._row:
                self.rows.append(self._row)
            self._row = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


def parse_holdings(text: str) -> dict:
    # Extract the HTML inside var apidata={ content:"..." }
    m = re.search(r'content:"(.*)"\s*[,}]', text, re.S)
    html = m.group(1).replace('\\"', '"') if m else text
    label_m = re.search(r"(\d{4}年\d季度)", html)
    date_m = re.search(r"截止至：<font[^>]*>([\d-]+)</font>", html)
    parser = _TableParser()
    parser.feed(html)
    holdings = []
    for row in parser.rows:
        # data rows: 序号, 股票代码, 股票名称, 最新价, 涨跌幅, 相关资讯, 占净值比例, 持股数, 持仓市值
        if len(row) >= 7 and re.fullmatch(r"\d+", row[0] or "") and row[1]:
            wm = re.search(r"([\d.]+)\s*%", row[6])
            if not wm:
                continue
            holdings.append({"code": row[1].strip(), "name": row[2].strip(), "weight": float(wm.group(1))})
    return {
        "holdings": holdings[:10],
        "report_label": label_m.group(1) if label_m else None,
        "report_date": date_m.group(1) if date_m else None,
    }


_holdings_memo: dict = {}  # fund_code -> (payload, fetched_at); fresh only, 600s


async def fetch_holdings(code: str) -> dict:
    memo = _holdings_memo.get(code)
    if memo and time.time() - memo[1] < _HOLDINGS_MEMO_TTL and not memo[0].get("stale"):
        return memo[0]
    with db() as conn:
        row = conn.execute("SELECT * FROM holdings_cache WHERE fund_code=?", (code,)).fetchone()
    if row and time.time() - row["fetched_at"] < HOLDINGS_TTL:
        payload = {"holdings": json.loads(row["holdings_json"]), "report_label": row["report_label"],
                   "report_date": row["report_date"], "source": _holding_row_source(row), "stale": False}
        _holdings_memo[code] = (payload, time.time())
        _memo_invalidate("holdings", code)
        return payload
    try:
        resp = await upstream_get(
            f"https://fundf10.eastmoney.com/FundArchivesDatas.aspx?type=jjcc&code={code}&topline=10&year=&month=&rt=0.1",
            referer=f"https://fundf10.eastmoney.com/ccmx_{code}.html",
        )
        parsed = await asyncio.to_thread(parse_holdings, resp.text)
        if not parsed["holdings"]:
            raise ValueError("no holdings parsed")
        with db() as conn:
            conn.execute(
                "INSERT INTO holdings_cache(fund_code, holdings_json, report_label, report_date, source, fetched_at) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(fund_code) DO UPDATE SET holdings_json=excluded.holdings_json, report_label=excluded.report_label, report_date=excluded.report_date, source=excluded.source, fetched_at=excluded.fetched_at",
                (code, json.dumps(parsed["holdings"], ensure_ascii=False), parsed["report_label"], parsed["report_date"], "jjcc", time.time()),
            )
        payload = {**parsed, "stale": False, "source": "jjcc"}
        _holdings_memo[code] = (payload, time.time())
        _memo_invalidate("holdings", code)
        return payload
    except Exception:
        # Eastmoney jjcc failed/empty -> fuyao fallback (v1.4.7). Only a
        # non-empty result is cached (mirrors the jjcc empty check).
        if FUYAO_ENABLED:
            parsed, _ratio = await _fuyao_holdings_raw(code)
            if parsed and parsed["holdings"]:
                with db() as conn:
                    conn.execute(
                        "INSERT INTO holdings_cache(fund_code, holdings_json, report_label, report_date, source, fetched_at) VALUES(?,?,?,?,?,?) "
                        "ON CONFLICT(fund_code) DO UPDATE SET holdings_json=excluded.holdings_json, report_label=excluded.report_label, report_date=excluded.report_date, source=excluded.source, fetched_at=excluded.fetched_at",
                        (code, json.dumps(parsed["holdings"], ensure_ascii=False), parsed["report_label"], parsed["report_date"], "fuyao", time.time()),
                    )
                payload = {**parsed, "stale": False, "source": "fuyao"}
                _holdings_memo[code] = (payload, time.time())
                return payload
        # QDII overseas fallback (TrueNAV 1.2 QDII 适配): jjcc and fuyao
        # both empty (e.g. 968061 — QDII holdings are not in jjcc).
        # Only a validated overseas result replaces the cache; a failure
        # never clears cached holdings (stale row below).
        overseas, _overseas_status = await fetch_overseas_holdings(code)
        if overseas and overseas["holdings"]:
            _cache_holdings(code, overseas, "overseas", row)
            payload = {**overseas, "stale": False}
            _holdings_memo[code] = (payload, time.time())
            return payload
        if row:
            return {"holdings": json.loads(row["holdings_json"]), "report_label": row["report_label"],
                    "report_date": row["report_date"], "source": _holding_row_source(row), "stale": True}
        return {"holdings": [], "report_label": None, "report_date": None, "source": None, "stale": True}


# ---------------------------------------------------------------- QDII overseas fallback (TrueNAV 1.2 QDII 适配)
# 2026-12-01: some QDII funds disclose no holdings in Eastmoney jjcc
# (verified: 968061/968062/968063 return content:"" while 024481 works)
# and no fuyao holdings either. For the pilot funds below, fall back to
# the Tiantian overseas archive (overseas.1234567.com.cn, no login):
# JSONP MethodJJZH gives the top-10 by English name + region + weight
# for a quarter-end date. English names carry no stock code, so the
# name -> code mapping is persisted (overseas_stock_map, human-verified
# seed) and reused; quotes come from Sina (A/HK), Eastmoney ulist
# (JP/KR/TW) with TWSE for TW (178) and Yahoo chart for JP/KR (176/177)
# when ulist fails. The estimate is local-currency
# stock moves only — no FX overlay — which matches the pilot's
# RMB-hedged share class (968061); the unhedged siblings share the
# holdings but not the hedge. When the fallback cannot produce a
# trustworthy estimate the fund degrades to official-NAV-only (see
# _overseas_estimate_ok). Coverage extension under TrueNAV 1.2, not an
# accuracy change: no beta / MAE change, no version bump.
OVERSEAS_HKFCODE_SEED = {"968061": "1002075741", "968062": "1002075741",
                         "968063": "1002075741"}
# name_key (lowercased English name) -> (local code, market). Verified
# 2026-12-01 against the 2026-09-30 top-10 + known listings. Samsung
# is the COMMON share 005930, never the 005935 preferred share.
OVERSEAS_STOCK_SEED = {
    "taiwan semiconductor manufacturing": ("2330", "TW"),
    "samsung electronics": ("005930", "KR"),
    "sk hynix": ("000660", "KR"),
    "nintendo": ("7974", "JP"),
    "kioxia holdings": ("285A", "JP"),
    "tencent holdings": ("00700", "HK"),
    "zhongji innolight": ("300308", "A"),
    "shengyi technology": ("600183", "A"),
    "netease": ("09999", "HK"),
    "recruit holdings": ("6098", "JP"),
}
OVERSEAS_MARKET_BY_REGION = {"日本": "JP", "韩国": "KR", "中国台湾": "TW"}
OVERSEAS_MAX_REPORT_AGE_DAYS = 180   # older reports degrade to NAV-only
OVERSEAS_MIN_QUOTED_SHARE = 0.5      # quoted weight / disclosed coverage
OVERSEAS_CHECK_TTL = 86400           # at most one overseas check per fund per day
OVERSEAS_PAGESIZE = 5


class _OverseasHttpLimited(Exception):
    """Overseas archive answered 429/403 (or its circuit breaker is open)."""


def _parse_jsonp(text: str):
    """JSONP body xxx({...}) -> parsed dict, or None when unparseable."""
    try:
        text = (text or "").strip()
        m = re.match(r"^[A-Za-z_$][\w$]*\((.*)\)\s*;?\s*$", text, re.S)
        if not m:
            return None
        return json.loads(m.group(1))
    except Exception:
        return None


def parse_overseas_holdings(text: str) -> Optional[dict]:
    """Parse one overseas-archive JSONP page -> {holdings, report_date,
    page_count, total_count}, or None when the payload is unusable (bad
    JSONP / Code != "1"). An empty Data list is a valid empty page (no
    disclosure for that quarter-end), not a parse failure. Rows:
    ITEMNAME (English name), IREGION (region), PCTNV (weight %)."""
    data = _parse_jsonp(text)
    if not isinstance(data, dict) or data.get("Code") != "1":
        return None
    rows = data.get("Data") or []
    holdings = []
    for r in rows:
        try:
            w = float(r.get("PCTNV"))
        except (TypeError, ValueError):
            continue
        name = str(r.get("ITEMNAME") or "").strip()
        if not name or w <= 0:
            continue
        holdings.append({"name": name, "weight": w,
                         "region": str(r.get("IREGION") or "").strip(),
                         "report_date": str(r.get("ENDDATE") or "").strip() or None})
    try:
        page_count = int(data.get("PageCount") or 1)
    except (TypeError, ValueError):
        page_count = 1
    try:
        total_count = int(data.get("TotalCount") or len(holdings))
    except (TypeError, ValueError):
        total_count = len(holdings)
    return {"holdings": holdings,
            "report_date": str(data.get("Date") or "").strip() or None,
            "page_count": max(page_count, 1), "total_count": total_count}


def _overseas_quarter_label(report_date: Optional[str]) -> Optional[str]:
    try:
        y, m, _d = (int(x) for x in (report_date or "").split("-"))
        return f"{y}年{(m - 1) // 3 + 1}季度"
    except Exception:
        return None


def _overseas_quarter_ends(today=None, n: int = 4):
    """Most recent n quarter-end dates (YYYY-MM-DD) on/before today.
    Holdings disclose quarterly and the JSONP call needs an exact report
    cutoff (2026-09 returns empty; 2026-09-30 works). The latest
    quarter-end is only tried after its disclosure would exist — e.g.
    on 2026-09-30 itself the latest candidate is 2026-06-30."""
    today = today or datetime.now(CN_TZ).date()
    y, m = today.year, today.month
    if m <= 3:
        yy, mm = y - 1, 12
    elif m <= 6:
        yy, mm = y, 3
    elif m <= 9:
        yy, mm = y, 6
    else:
        yy, mm = y, 9
    ends = []
    for _ in range(n):
        last_day = {3: 31, 6: 30, 9: 30, 12: 31}[mm]
        ends.append(f"{yy:04d}-{mm:02d}-{last_day:02d}")
        mm -= 3
        if mm <= 0:
            mm += 12
            yy -= 1
    return ends


def _overseas_name_key(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip().lower())


def _overseas_hkfcode(code: str) -> Optional[str]:
    """Overseas-archive fund id for a fund code: pilot seed first, then
    the persisted map (future funds can be added without a code change)."""
    code = (code or "").strip()
    if code in OVERSEAS_HKFCODE_SEED:
        return OVERSEAS_HKFCODE_SEED[code]
    try:
        with db() as conn:
            row = conn.execute(
                "SELECT hkfcode FROM overseas_fund_map WHERE fund_code=?",
                (code,)).fetchone()
        return row["hkfcode"] if row else None
    except Exception:
        return None


def _overseas_lookup_map(name_en: str):
    """(code, market) for an overseas holding name, or None. Seed rows
    are human-verified; suggest-learned rows are used too (exact-name
    match only — see _suggest_stock_secid)."""
    key = _overseas_name_key(name_en)
    if not key:
        return None
    try:
        with db() as conn:
            row = conn.execute(
                "SELECT code, market FROM overseas_stock_map WHERE name_key=?",
                (key,)).fetchone()
        if row:
            return row["code"], row["market"]
    except Exception:
        pass
    return OVERSEAS_STOCK_SEED.get(key)


def _overseas_map_holding(h: dict) -> dict:
    """Attach the unified holding model to one overseas row: code +
    market from the persisted map when known, else the region (JP/KR/TW
    only — 中国内地/中国香港 name companies, not listings, so no market
    is guessed there). Unmapped rows keep their weight with an empty
    code: no quote is invented for them, and the estimate quality gate
    counts them as unquoted."""
    m = _overseas_lookup_map(h.get("name") or "")
    if m:
        code, market = m
    else:
        market = OVERSEAS_MARKET_BY_REGION.get((h.get("region") or "").strip())
        code = ""
    return {"code": code, "name": h.get("name") or "", "weight": h.get("weight") or 0.0,
            "market": market, "region": h.get("region") or ""}


async def _overseas_holdings_page(hkfcode: str, date_str: str, pageindex: int):
    """One JSONP page from the overseas archive. Raises
    _OverseasHttpLimited on 429/403 (or a tripped breaker); other
    upstream errors propagate; unusable payloads return None."""
    url = ("https://overseas.1234567.com.cn/overseasapi/OpenApiHander.ashx"
           f"?api=HKFDApi&m=MethodJJZH&action=1&hkfcode={hkfcode}"
           f"&date={date_str}&pageindex={pageindex}"
           f"&pagesize={OVERSEAS_PAGESIZE}&callback=xxx")
    try:
        resp = await upstream_get(
            url, referer="https://overseas.1234567.com.cn/", timeout=15)
    except httpx.HTTPStatusError as e:
        if e.response is not None and e.response.status_code in (429, 403):
            raise _OverseasHttpLimited(f"HTTP {e.response.status_code}")
        raise
    except RuntimeError as e:
        if "circuit open" in str(e):
            raise _OverseasHttpLimited(str(e))
        raise
    return parse_overseas_holdings(resp.text)


async def fetch_overseas_holdings(code: str):
    """(payload|None, status) from the Tiantian overseas archive.

    Status: ok | not_pilot | parse_fail | empty_table | http_limited |
    http_error | stale_report. Checked at most once a day per fund
    (overseas_fund_map.last_checked_at); a failure never clears cached
    holdings — the caller falls back to the stale row. Never raises:
    any unexpected error is reported as http_error.
    """
    hkfcode = _overseas_hkfcode(code)
    if not hkfcode:
        return None, "not_pilot"
    try:
        with db() as conn:
            mrow = conn.execute(
                "SELECT last_checked_at, last_status FROM overseas_fund_map "
                "WHERE fund_code=?", (code,)).fetchone()
        if mrow and mrow["last_checked_at"] and \
                time.time() - mrow["last_checked_at"] < OVERSEAS_CHECK_TTL and \
                mrow["last_status"] not in (None, "ok"):
            return None, mrow["last_status"]
    except Exception:
        pass
    status, payload = "empty_table", None
    try:
        for qdate in _overseas_quarter_ends():
            try:
                page0 = await _overseas_holdings_page(hkfcode, qdate, 0)
            except _OverseasHttpLimited:
                status = "http_limited"
                break
            except Exception:
                status = "http_error"
                break
            if page0 is None:
                status = "parse_fail"
                break
            if not page0["holdings"]:
                continue  # no disclosure for this quarter-end; try older
            holdings = list(page0["holdings"])
            for pi in range(1, page0["page_count"]):
                try:
                    pg = await _overseas_holdings_page(hkfcode, qdate, pi)
                except Exception:
                    break  # keep page 0; the coverage gate judges the rest
                if pg:
                    holdings.extend(pg["holdings"])
            report_date = page0["report_date"] or qdate
            try:
                age = (datetime.now(CN_TZ).date()
                       - date.fromisoformat(report_date)).days
            except Exception:
                age = OVERSEAS_MAX_REPORT_AGE_DAYS + 1
            if age > OVERSEAS_MAX_REPORT_AGE_DAYS:
                status = "stale_report"
                break
            mapped = [_overseas_map_holding(h) for h in holdings[:10]]
            if not any(h["weight"] > 0 for h in mapped):
                status = "empty_table"
                continue
            payload = {"holdings": mapped,
                       "report_label": _overseas_quarter_label(report_date),
                       "report_date": report_date, "source": "overseas"}
            status = "ok"
            break
    except Exception:
        status, payload = "http_error", None
    try:
        with db() as conn:
            conn.execute(
                "UPDATE overseas_fund_map SET last_checked_at=?, last_status=? "
                "WHERE fund_code=?", (time.time(), status, code))
    except Exception:
        pass
    return payload, status


_EM_PREFIX_BY_MARKET = {"JP": "176", "KR": "177", "TW": "178"}


def _direct_em_secid(code: str, market: Optional[str]) -> Optional[str]:
    """Eastmoney secid built directly from an exact local code + market.
    No suggest lookup: the code is exact (overseas-archive mapping), so
    a name-prefix search can never substitute a different listing —
    e.g. Samsung Electronics preferred 005935 for common 005930 — and a
    4-digit code never lands on the wrong market's 2330."""
    prefix = _EM_PREFIX_BY_MARKET.get((market or "").upper())
    if not prefix:
        return None
    c = (code or "").strip().upper()
    if not re.fullmatch(r"[0-9]{4}[A-Z]?|[0-9]{3}[A-Z]|[0-9]{6}", c):
        return None
    return f"{prefix}.{c}"


def _overseas_quote_symbol(code: str, market: Optional[str]) -> Optional[str]:
    """Quote-cache symbol for a holding with a known market: the
    Eastmoney secid for JP/KR/TW, the Sina symbol for A/HK/US."""
    m = (market or "").upper()
    if m in ("JP", "KR", "TW"):
        return _direct_em_secid(code, m)
    if m in ("HK", "A", "US"):
        return to_sina_symbol(code)
    return None


def _overseas_estimate_ok(coverage, quoted_w, report_date, today=None):
    """Quality gate for an overseas-sourced estimate. Returns
    (ok, reason): reason is None when ok, else a short Chinese note for
    the card. A thin or stale disclosure degrades to official-NAV-only
    instead of publishing a partial-coverage number as if it were the
    whole fund's move."""
    if not coverage or coverage <= 0:
        return False, "暂无持仓数据，仅显示官方净值"
    if quoted_w < OVERSEAS_MIN_QUOTED_SHARE * coverage:
        return False, "行情不足，仅显示官方净值"
    if report_date:
        try:
            rd = date.fromisoformat(report_date)
            today = today or datetime.now(CN_TZ).date()
            if (today - rd).days > OVERSEAS_MAX_REPORT_AGE_DAYS:
                return False, "持仓报告过旧，仅显示官方净值"
        except ValueError:
            return False, "持仓报告日期异常，仅显示官方净值"
    return True, None


def _holding_row_source(row) -> Optional[str]:
    try:
        return row["source"]
    except Exception:
        return None


def _cache_holdings(code: str, parsed: dict, source: str, old_row=None) -> bool:
    """Write a holdings payload to holdings_cache. A new result only
    replaces the cache when its report_date is not older than the cached
    one (overseas quarters arrive late; never regress to an older
    disclosure). Returns True when written."""
    new_date = parsed.get("report_date")
    if old_row is not None and old_row["report_date"] and new_date:
        if new_date < old_row["report_date"]:
            return False
    with db() as conn:
        conn.execute(
            "INSERT INTO holdings_cache(fund_code, holdings_json, report_label, report_date, source, fetched_at) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(fund_code) DO UPDATE SET holdings_json=excluded.holdings_json, report_label=excluded.report_label, report_date=excluded.report_date, source=excluded.source, fetched_at=excluded.fetched_at",
            (code, json.dumps(parsed["holdings"], ensure_ascii=False), parsed["report_label"], parsed["report_date"], source, time.time()),
        )
    _memo_invalidate("holdings", code)
    return True


def to_sina_symbol(code: str) -> Optional[str]:
    code = code.strip()
    if re.fullmatch(r"\d{6}", code):
        # SH: 6/9 stocks+B-shares, 5xxxxx ETF/LOF, 11xxxx convertibles.
        # SZ: 0/3 stocks, 15/16xxxx ETF/LOF, 12xxxx convertibles.
        # (11xxxx used to map to sz -- wrong market, no quote -- so SH
        # convertibles never counted as quotable holdings.)
        return ("sh" if code[0] in "69" or code.startswith(("5", "11"))
                else "sz") + code
    if re.fullmatch(r"\d{5}", code):
        return "hk" + code
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9.\-]*", code):
        return "gb_" + code.lower()  # US stocks via Sina gb_ symbols (verified 2026-11-19)
    return None


INDUSTRY_TTL = 30 * 86400        # seconds, DB cache for a resolved industry
INDUSTRY_FAIL_TTL = 600          # seconds, retry delay after a failed lookup
INDUSTRY_REF = "https://emweb.securities.eastmoney.com/"

# F10 throttles/closes connections under parallel bursts (observed
# 2026-11-21). 并发 2 + 0.3s 间隔的礼貌抓取参数在登记表
# （em_f10/ths_f10_concept 的 gate_group=f10 + min_interval），
# 由 upstream_get 统一放行，不再本地信号量。

# Manual sector table for overseas holdings (F10 has no US/HK industry
# lookup). Keys: US tickers (uppercase) and HK 5-digit codes. Extend as
# new names show up in watchlists; unknown codes simply get no sector.
MANUAL_SECTOR = {
    # US semiconductors / hardware
    "NVDA": "半导体", "AMD": "半导体", "INTC": "半导体", "MU": "半导体",
    "TSM": "半导体", "AVGO": "半导体", "MRVL": "半导体", "QCOM": "半导体",
    "TXN": "半导体", "ADI": "半导体", "ONTO": "半导体", "SKHY": "半导体",
    "ASML": "半导体", "STX": "半导体", "WDC": "半导体", "AMAT": "半导体",
    "LRCX": "半导体", "KLAC": "半导体",
    "LITE": "光通信", "COHR": "光通信",
    "AAPL": "消费电子",
    "MSFT": "软件",
    "GOOGL": "互联网", "GOOG": "互联网", "META": "互联网",
    "AMZN": "互联网", "NFLX": "互联网",
    "TSLA": "汽车",
    "LLY": "医药", "UNH": "医药", "JNJ": "医药",
    "JPM": "金融", "V": "金融", "MA": "金融",
    "XOM": "能源", "CVX": "能源",
    # HK
    "00700": "互联网", "09988": "互联网", "03690": "互联网", "09999": "互联网",
    "01810": "消费电子",
    "09868": "汽车", "02015": "汽车", "01211": "汽车",
    "02318": "金融", "01398": "金融", "00939": "金融", "00388": "金融",
    "00941": "通信",
    "01876": "消费", "02020": "消费", "09992": "消费",
    "02476": "半导体",
    # JP/KR/TW (overseas-archive pilot 968061 top-10, 2026-12-01)
    "2330": "半导体", "005930": "半导体", "000660": "半导体",
    "285A": "半导体", "7974": "消费电子",
}

# Short display names for CSRC level-2 industries (F10 INDUSTRYCSRC1 part
# after "-"). Full names are too long for the fund-card meta line and push
# the sector change % off-screen (user screenshot 2026-11-21). Grouping
# stays by full name; only the displayed sector name is shortened.
INDUSTRY_SHORT = {
    "计算机、通信和其他电子设备制造业": "电子设备",
    "电气机械和器材制造业": "电气机械",
    "专用设备制造业": "专用设备",
    "通用设备制造业": "通用设备",
    "汽车制造业": "汽车",
    "医药制造业": "医药",
    "化学原料和化学制品制造业": "化工",
    "化学纤维制造业": "化纤",
    "非金属矿物制品业": "非金属矿物",
    "黑色金属冶炼和压延加工业": "钢铁",
    "有色金属冶炼和压延加工业": "有色金属",
    "金属制品业": "金属制品",
    "酒、饮料和精制茶制造业": "酒饮料",
    "农副食品加工业": "农副食品",
    "食品制造业": "食品",
    "纺织服装、服饰业": "纺织服装",
    "纺织业": "纺织",
    "橡胶和塑料制品业": "橡塑",
    "软件和信息技术服务业": "软件信息",
    "互联网和相关服务": "互联网",
    "货币金融服务": "银行",
    "资本市场服务": "证券",
    "保险业": "保险",
    "房地产业": "房地产",
    "土木工程建筑业": "建筑",
    "电力、热力生产和供应业": "电力",
    "农、林、牧、渔业": "农林牧渔",
    "石油和天然气开采业": "油气开采",
    "煤炭开采和洗选业": "煤炭",
    "有色金属矿采选业": "有色采选",
    "黑色金属矿采选业": "黑色采选",
    "仪器仪表制造业": "仪器仪表",
    "造纸和纸制品业": "造纸",
    "印刷和记录媒介复制业": "印刷",
    "家具制造业": "家具",
    "皮革、毛皮、羽毛及其制品和制鞋业": "皮革制鞋",
    "木材加工和木、竹、藤、棕、草制品业": "木材加工",
    "文教、工美、体育和娱乐用品制造业": "文体用品",
    "废弃资源综合利用业": "环保回收",
    "其他制造业": "其他制造",
    "铁路、船舶、航空航天和其他运输设备制造业": "运输设备",
    "水上运输业": "水运",
    "航空运输业": "航空",
    "道路运输业": "公路运输",
    "仓储业": "仓储",
    "批发业": "批发",
    "零售业": "零售",
    "住宿业": "住宿",
    "餐饮业": "餐饮",
    "电信、广播电视和卫星传输服务": "通信",
    "广播、电视、电影和影视录音制作业": "传媒影视",
    "新闻和出版业": "出版",
    "研究和试验发展": "研发",
    "专业技术服务业": "专业服务",
    "商务服务业": "商务服务",
    "公共设施管理业": "公共设施",
    "生态保护和环境治理业": "环保",
    "卫生": "卫生",
    "教育": "教育",
}


def _short_industry(name: str) -> str:
    """Short display name for a sector. Manual-table names (半导体 etc.)
    are already short and pass through; unmapped CSRC names longer than
    8 chars drop a trailing 制造业 (keeping at least 4 chars)."""
    short = INDUSTRY_SHORT.get(name)
    if short:
        return short
    if len(name) > 8 and name.endswith("制造业") and len(name) - 3 >= 4:
        return name[:-3]
    return name


_industry_memo: dict = {}  # holding code -> (industry, fetched_at); resolved only, 3600s


async def fetch_industry(code: str) -> Optional[str]:
    """Sector/industry (shortened display name) for a holding code.
    Overseas codes (US tickers, HK 5-digit) resolve via MANUAL_SECTOR.
    A-share 6-digit codes use Eastmoney F10 CompanySurvey CSRC industry,
    DB-cached 30 days (failures cached 10 minutes). Returns None when unknown.
    Verified 2026-11-21: SH600519 -> 制造业-酒、饮料和精制茶制造业."""
    code = (code or "").strip()
    memo = _industry_memo.get(code)
    if memo and time.time() - memo[1] < _INDUSTRY_MEMO_TTL:
        return memo[0]
    manual = MANUAL_SECTOR.get(code.upper()) or MANUAL_SECTOR.get(code)
    if manual:
        _industry_memo[code] = (manual, time.time())
        return manual
    if not re.fullmatch(r"\d{6}", code):
        return None
    with db() as conn:
        row = conn.execute(
            "SELECT industry, fetched_at FROM stock_industry WHERE code=?", (code,)
        ).fetchone()
    if row:
        age = time.time() - row["fetched_at"]
        if row["industry"] and age < INDUSTRY_TTL:
            _industry_memo[code] = (row["industry"], time.time())
            return row["industry"]
        if not row["industry"] and age < INDUSTRY_FAIL_TTL:
            return None
    if code.startswith("92") or code[0] in "48":
        prefix = "BJ"
    elif code[0] in "695" or code.startswith("11"):
        prefix = "SH"
    else:
        prefix = "SZ"
    industry = None
    # F10 endpoint is flaky under load (~50% connection-closed observed
    # 2026-11-21): 登记表限并发+间隔，retry up to 5 times with backoff;
    # 熔断/预算抑制时立即放弃，不空转重试。
    for attempt, backoff in enumerate((0.5, 1, 2, 3, 0)):
        try:
            resp = await upstream_get(
                f"https://emweb.securities.eastmoney.com/PC_HSF10/CompanySurvey/PageAjax?code={prefix}{code}",
                referer=INDUSTRY_REF, timeout=10)
            jbzl = resp.json().get("jbzl")
            if isinstance(jbzl, list):
                jbzl = jbzl[0] if jbzl else None
            raw = (jbzl or {}).get("INDUSTRYCSRC1") or ""
            raw = raw.strip()
            if raw:
                industry = raw.split("-", 1)[1].strip() if "-" in raw else raw
            break
        except _upstream_reg.UpstreamSuppressed:
            industry = None
            break
        except Exception:
            industry = None
            if backoff:
                await asyncio.sleep(backoff)
    if industry:
        with db() as conn:
            conn.execute(
                "INSERT INTO stock_industry(code, industry, fetched_at) VALUES(?,?,?) "
                "ON CONFLICT(code) DO UPDATE SET industry=excluded.industry, fetched_at=excluded.fetched_at",
                (code, industry, time.time()))
        _industry_memo[code] = (industry, time.time())
        return industry
    # Failure: keep a stale resolved industry if we have one; otherwise
    # cache the failure so we don't hammer the endpoint.
    if row and row["industry"]:
        _industry_memo[code] = (row["industry"], time.time())
        return row["industry"]
    with db() as conn:
        conn.execute(
            "INSERT INTO stock_industry(code, industry, fetched_at) VALUES(?,?,?) "
            "ON CONFLICT(code) DO UPDATE SET industry=excluded.industry, fetched_at=excluded.fetched_at",
            (code, "", time.time()))
    return None


ET_TZ = ZoneInfo("America/New_York")
CN_TZ = ZoneInfo("Asia/Shanghai")
_MONTHS = {m: i + 1 for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"])}


# Trading-holiday calendars (hard-coded: no reliable free calendar API
# in the current sources — Eastmoney/Sina don't expose one).
# NYSE: nyse.com holiday calendar. US_HOLIDAYS = full closures only;
# US_EARLY_CLOSE = 13:00 ET closes (regular session 09:30-13:00, then
# post). 2026: Nov 27 (day after Thanksgiving), Dec 24 (Christmas Eve).
# 2027: ONLY Nov 26 — Dec 24, 2027 is Christmas observed (full closure,
# already in US_HOLIDAYS) and Jul 2, 2027 is a full session (no early
# close). 2025-12-25 is a lookback anchor for last-trading-day queries
# in early Jan 2026.
# SSE: 2026 notice 上证公告〔2025〕45号, weekday closures only
# (weekends are already excluded by the weekday check). The 2027 SSE
# notice is published each December — extend CN_HOLIDAYS when it lands
# (Dec 2026); unknown years degrade to weekday-only.
US_HOLIDAYS = frozenset({
    date(2025, 12, 25),
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16),
    date(2026, 4, 3), date(2026, 5, 25), date(2026, 6, 19),
    date(2026, 7, 3), date(2026, 9, 7), date(2026, 11, 26),
    date(2026, 12, 25),
    date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15),
    date(2027, 3, 26), date(2027, 5, 31), date(2027, 6, 18),
    date(2027, 7, 5), date(2027, 9, 6), date(2027, 11, 25),
    date(2027, 12, 24),
})
US_EARLY_CLOSE = frozenset({
    date(2026, 11, 27), date(2026, 12, 24),
    date(2027, 11, 26),
})
CN_HOLIDAYS = frozenset({
    date(2026, 1, 1),
    date(2026, 2, 16), date(2026, 2, 17), date(2026, 2, 18),
    date(2026, 2, 19), date(2026, 2, 20), date(2026, 2, 23),
    date(2026, 4, 6),
    date(2026, 5, 1), date(2026, 5, 4), date(2026, 5, 5),
    date(2026, 6, 19),
    date(2026, 9, 25),
    date(2026, 10, 1), date(2026, 10, 2), date(2026, 10, 5),
    date(2026, 10, 6), date(2026, 10, 7),
})


def _is_us_trading_day(d) -> bool:
    return d.weekday() < 5 and d not in US_HOLIDAYS


def _us_holiday_fund(now_et, holdings) -> bool:
    """True when a fund's holdings are all US stocks and today (ET) is
    a US holiday: no session today, so there is no estimate to compute
    (exp3 state handling, adopted for coverage: holiday holdings are
    frozen at 0.00% and counted as quoted in the backtest; live, the
    all-US fund shows 休市 / 休市无估值 and no curve point is drawn).
    Mixed funds are False -- their non-US sleeve still trades."""
    return (now_et.date() in US_HOLIDAYS and bool(holdings)
            and all(market_of_holding(h.get("code")) == "US"
                    for h in holdings))


def _us_close_mins(d) -> int:
    """Regular-session close in ET minutes: 13:00 on early-close days,
    else 16:00."""
    return 780 if d in US_EARLY_CLOSE else 960


def _is_cn_trading_day(d) -> bool:
    return d.weekday() < 5 and d not in CN_HOLIDAYS


def _last_us_trading_day(d):
    """Most recent US trading day on or before date d."""
    while not _is_us_trading_day(d):
        d -= timedelta(days=1)
    return d


def _last_cn_trading_day(d):
    """Most recent A-share trading day on or before date d."""
    while not _is_cn_trading_day(d):
        d -= timedelta(days=1)
    return d


def _us_quote_ref_day(now_et: datetime):
    """ET date a US quote must carry to be fresh: today once the
    session has started (09:30 ET), else the previous trading day
    (pre-open / overnight quotes are still the last close)."""
    if now_et.hour * 60 + now_et.minute >= 570:
        return _last_us_trading_day(now_et.date())
    return _last_us_trading_day(now_et.date() - timedelta(days=1))


def _cn_quote_ref_day(now_cn: datetime):
    """Same rule for A/HK quotes (09:30 Asia/Shanghai)."""
    if now_cn.hour * 60 + now_cn.minute >= 570:
        return _last_cn_trading_day(now_cn.date())
    return _last_cn_trading_day(now_cn.date() - timedelta(days=1))


def _jp_kr_quote_ref_day(now_cn: datetime):
    """Beijing date a JP/KR ulist quote must carry to be fresh.
    JP/KR open 09:00 JST/KST = 08:00 Beijing; from the open only
    today's date counts, so a weekday holiday's replay (yesterday's
    date) is stale. Before the open the fresh quote is the last
    session's close (previous weekday). Weekends have no JP/KR
    session at all, so the ref is today and any replayed quote
    (Friday or earlier) is stale. No JP/KR holiday table exists —
    a weekday holiday is caught the same way, because its replay
    carries the previous trading day. Mirrors _cn_quote_ref_day."""
    today = now_cn.date()
    if today.weekday() >= 5:
        return today
    if now_cn.hour * 60 + now_cn.minute >= 480:
        return today
    d = today - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def us_session(now_et: Optional[datetime] = None) -> str:
    """US market session in ET (Mon-Fri): pre 04:00-09:30, trading 09:30-16:00
    (09:30-13:00 on US_EARLY_CLOSE days), post from the close to 20:00,
    else closed. US holidays (US_HOLIDAYS) are closed all day — no
    pre/post session either."""
    if now_et is None:
        now_et = datetime.now(ET_TZ)
    if now_et.date() in US_HOLIDAYS:
        return "closed"
    if now_et.weekday() >= 5:
        return "closed"
    mins = now_et.hour * 60 + now_et.minute
    if 240 <= mins < 570:
        return "pre"
    close = _us_close_mins(now_et.date())
    if 570 <= mins < close:
        return "trading"
    if close <= mins < 1200:
        return "post"
    return "closed"


def parse_ext_timestamp(s: str, now_et: datetime) -> Optional[datetime]:
    """Parse a Sina extended-hours timestamp like 'Nov 19 07:59PM EST'.

    Returns the ET datetime of the print (date + time) or None. The year is
    taken from now_et, adjusted across the year boundary to the closest match.
    """
    m = re.match(r"([A-Z][a-z]{2})\s+(\d{1,2})\s+(\d{1,2}):(\d{2})\s*([AP]M)", (s or "").strip())
    if not m:
        return None
    month = _MONTHS.get(m.group(1))
    if not month:
        return None
    day = int(m.group(2))
    hour = int(m.group(3)) % 12 + (12 if m.group(5) == "PM" else 0)
    minute = int(m.group(4))
    try:
        cand = datetime(now_et.year, month, day, hour, minute, tzinfo=ET_TZ)
        # Year boundary: pick the year that puts the date closest to today.
        if (cand.date() - now_et.date()).days > 183:
            cand = datetime(now_et.year - 1, month, day, hour, minute, tzinfo=ET_TZ)
        elif (now_et.date() - cand.date()).days > 183:
            cand = datetime(now_et.year + 1, month, day, hour, minute, tzinfo=ET_TZ)
    except ValueError:
        return None
    return cand


def _last_regular_close(now_et: datetime) -> datetime:
    """Most recent regular-session close at or before now_et (16:00 ET,
    13:00 on US_EARLY_CLOSE days; weekends and US holidays skipped)."""
    close_hour = 13 if now_et.date() in US_EARLY_CLOSE else 16
    d = now_et.replace(hour=close_hour, minute=0, second=0, microsecond=0)
    if d > now_et:
        d -= timedelta(days=1)
    while d.weekday() >= 5 or d.date() in US_HOLIDAYS:
        d -= timedelta(days=1)
    return d.replace(hour=13 if d.date() in US_EARLY_CLOSE else 16)


def us_quote_with_ext(fields: list, now_et: Optional[datetime] = None) -> dict:
    """Build a US quote dict from Sina gb_ fields.

    Regular layout: 0=name, 1=current, 2=change%, 3=Beijing datetime, 26=prev close.
    Extended hours: 21=ext price, 24=ext timestamp ('Nov 19 07:59PM EST').

    Returns BOTH changes:
    - change_pct: regular-session change (live price during regular hours,
      last close otherwise) — feeds the close-based main estimate.
    - change_pct_ext: extended-hours change (ext price vs prev close), or
      None when not valid — feeds the separate pre/post estimate.
    Ext is valid when:
    - pre/post session with a same-ET-date ext print, or
    - closed (overnight/weekend) and the ext print is from the most recent
      regular trading day's post session (at/after its 16:00 ET close) and
      no more than 4 days old.
    Regular session never has ext. Malformed ext data -> None.
    """
    if now_et is None:
        now_et = datetime.now(ET_TZ)
    cur = float(fields[1])
    prev = float(fields[26]) if len(fields) > 26 and fields[26] else cur
    change_pct = float(fields[2]) if len(fields) > 2 and fields[2] else 0.0
    if cur <= 0 and prev > 0:
        # Pre-open Sina may return 0 as current; treat as prev close (0 change).
        cur = prev
        change_pct = 0.0
    if now_et.date() in US_HOLIDAYS:
        # Holiday: no US session today — Sina replays the last close
        # with the previous session's change (2026-11-26 Thanksgiving:
        # 002891 replayed 11-25's -1.39%). Carry the close, no move.
        change_pct = 0.0
        cur = prev
    else:
        # Stale quote: the Beijing timestamp (field 3), read in ET,
        # must be the last session day (see _us_quote_ref_day); anything
        # older is a stuck feed, not today's move. Unparseable -> keep.
        try:
            qt = (fields[3] if len(fields) > 3 else "") or ""
            qet = datetime.strptime(qt.strip(), "%Y-%m-%d %H:%M:%S") \
                .replace(tzinfo=CN_TZ).astimezone(ET_TZ).date()
            if qet < _us_quote_ref_day(now_et):
                change_pct = 0.0
                cur = prev
        except (ValueError, TypeError, IndexError):
            pass
    change_pct_ext = None
    current_ext = None
    try:
        sess = us_session(now_et)
        if sess != "trading" and now_et.date() not in US_HOLIDAYS \
                and len(fields) > 24 and fields[21]:
            ext_price = float(fields[21])
            ext_dt = parse_ext_timestamp(fields[24], now_et)
            if ext_price > 0 and prev > 0 and ext_dt is not None:
                use_ext = False
                if sess in ("pre", "post") and ext_dt.date() == now_et.date():
                    use_ext = True
                elif sess == "closed" and ext_dt >= _last_regular_close(now_et) \
                        and now_et - ext_dt <= timedelta(days=4):
                    use_ext = True
                if use_ext:
                    current_ext = ext_price
                    change_pct_ext = (ext_price - prev) / prev * 100
    except Exception:
        pass  # malformed ext data -> no ext change
    return {"name": fields[0], "prev_close": prev, "current": cur,
            "change_pct": change_pct,
            "current_ext": current_ext, "change_pct_ext": change_pct_ext,
            "quote_time": fields[3] if len(fields) > 3 else None}


_quote_cache: dict = {"at": 0.0, "quotes": {}}
_QUOTE_CACHE_CAP = 5000


def _bounded_quotes(cached: dict, quotes: dict) -> dict:
    """Merge fresh quotes, FIFO-capped (was merge-forever: every
    symbol ever quoted stayed resident). Fresh symbols move to the
    newest end so eviction drops the stalest first."""
    merged = {**cached, **quotes}
    _trim_cache(merged, _QUOTE_CACHE_CAP)
    return merged
_quote_refresh_lock = asyncio.Lock()
_quote_refresh_task: Optional[asyncio.Task] = None


async def _fetch_em_quotes(secids: list[str]) -> dict:
    """Batch quotes for JP/KR/TW Eastmoney secids via ulist (push2delay;
    push2 302-redirects there). Grouped by market prefix so identical
    local codes in different markets (2330 JP vs TW) can't collide.
    Returns {secid: {name, prev_close, current, change_pct, quote_time}}
    in the same shape as Sina quotes (verified 2026-11-20: f2 price,
    f3 change%, f18 prev close match trends2 last close / preClose).
    f124 is the quote's trade timestamp (live-verified 2026-12-04:
    Nintendo 1796346874 = 10:14 JST, NVDA 1796331600 = 16:00 ET close;
    trends2 last row 09:16 Beijing agrees to the minute) — the JP/KR
    date guard below reads the quote date off it."""
    out = {}
    by_prefix: dict = {}
    for s in secids:
        by_prefix.setdefault(s.split(".", 1)[0], []).append(s)
    now_cn = datetime.now(CN_TZ)
    qtime = now_cn.strftime("%Y-%m-%d %H:%M:%S")
    for prefix, group in by_prefix.items():
        try:
            resp = await upstream_get(
                "https://push2delay.eastmoney.com/api/qt/ulist.np/get?secids=" +
                ",".join(group) + "&fields=f2,f3,f12,f14,f18,f124&fltt=2",
                referer="https://quote.eastmoney.com/", timeout=15)
            rows = ((resp.json().get("data") or {}).get("diff")) or []
            want = {s.split(".", 1)[1]: s for s in group}
            for r in rows:
                secid = want.get(str(r.get("f12") or ""))
                cur, prev, chg = _fnum(r.get("f2")), _fnum(r.get("f18")), _fnum(r.get("f3"))
                if secid and prev and cur is not None and cur <= 0:
                    # Pre-open current=0; treat as prev close (0 change).
                    cur, chg = prev, 0.0
                if secid and cur and prev and prefix in ("176", "177"):
                    # JP/KR date guard (item 7): ulist replays the last
                    # close with the previous session's change on JP/KR
                    # holidays and weekends. A quote whose f124 date is
                    # older than the ref day carries the close with no
                    # move — same as the A/HK/US holiday handling.
                    # Missing/zero/unparseable f124 keeps the quote
                    # (fail-open, like the HK/US stale-date checks).
                    try:
                        ts = _fnum(r.get("f124"))
                        if ts:
                            qdate = datetime.fromtimestamp(ts, tz=_JP_KR_TZ).date()
                            if qdate < _jp_kr_quote_ref_day(now_cn):
                                chg, cur = 0.0, prev
                    except (ValueError, TypeError, OverflowError, OSError):
                        pass
                if secid and cur and prev:
                    out[secid] = {"name": r.get("f14"), "prev_close": prev, "current": cur,
                                  "change_pct": chg if chg is not None else (cur - prev) / prev * 100,
                                  "quote_time": qtime}
        except Exception:
            continue
    return out


# Taiwan TWSE/TPEx official OpenAPI (Layer 14 of simonlin1212/global-
# stock-data, S-tier, zero-auth): the TW quote leg now that Eastmoney
# ulist 502s. Only the latest trading day is published — no history,
# no intraday — so a row whose Date is not today is expired and yields
# no quote (yesterday's move is never replayed as today's). One
# full-market file per exchange, cached 10 min (the file itself changes
# once a day); a failed fetch just leaves the symbol unquoted.
_TWSE_API = {
    "twse": ("https://openapi.twse.com.tw/v1",
             "/exchangeReport/STOCK_DAY_ALL",
             {"code": "Code", "name": "Name", "close": "ClosingPrice",
              "change": "Change"}),
    "tpex": ("https://www.tpex.org.tw/openapi/v1",
             "/tpex_mainboard_daily_close_quotes",
             {"code": "SecuritiesCompanyCode", "name": "CompanyName",
              "close": "Close", "change": "Change"}),
}
_TWSE_SNAPSHOT_TTL = 600  # seconds; file changes once a day
_twse_snapshot_cache: dict = {}  # url -> (fetched_at, rows)


def _tw_roc_to_iso(s) -> Optional[str]:
    """ROC date 1151201 -> 2026-12-01; 11509 -> 2026-09; else None."""
    s = (s or "").strip()
    if s.isdigit() and len(s) in (7, 5):
        y = int(s[:3]) + 1911
        return f"{y}-{s[3:5]}-{s[5:]}" if len(s) == 7 else f"{y}-{s[3:5]}"
    return None


def _tw_num(s):
    """TWSE numbers are plain strings ('2280.00', '0.0000'); commas are
    stripped defensively, blanks/dashes are None."""
    if s is None:
        return None
    s = str(s).strip().replace(",", "")
    if s in ("", "-", "--", "N/A", "X"):
        return None
    return _fnum(s)


async def _fetch_twse_snapshot(url: str) -> list:
    """One TWSE/TPEx full-market daily file, cached 10 min. Any failure
    (HTTP, bad JSON, non-list) returns [] — the caller treats the
    symbol as unquoted, never as a fabricated price."""
    hit = _twse_snapshot_cache.get(url)
    if hit and time.time() - hit[0] < _TWSE_SNAPSHOT_TTL:
        return hit[1]
    try:
        resp = await upstream_get(url, timeout=15)
        rows = resp.json()
    except Exception:
        return []
    if not isinstance(rows, list) or not rows:
        return []
    _twse_snapshot_cache[url] = (time.time(), rows)
    return rows


async def _fetch_twse_quotes(secids: list[str], today=None) -> dict:
    """Batch quotes for TW Eastmoney secids (178.xxxx) via TWSE/TPEx
    OpenAPI. Returns {secid: {name, prev_close, current, change_pct,
    quote_time}} in the same shape as _fetch_em_quotes. TWSE is tried
    first, TPEx (OTC) only when the code is not listed; a row is used
    only when its Date is today — otherwise the symbol stays unquoted.
    `today` is injectable for tests; production passes nothing."""
    out = {}
    if not secids:
        return out
    today = today or datetime.now(CN_TZ).date()
    qtime = datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")
    for secid in secids:
        code = secid.split(".", 1)[1] if "." in secid else secid
        for market in ("twse", "tpex"):
            base, path, fields = _TWSE_API[market]
            rows = await _fetch_twse_snapshot(base + path)
            row = next((r for r in rows
                        if str(r.get(fields["code"]) or "").strip().upper()
                        == code.upper()), None)
            if row is None:
                continue
            if _tw_roc_to_iso(row.get("Date")) != today.isoformat():
                break  # listed, but the file is not today's: expired
            close = _tw_num(row.get(fields["close"]))
            chg = _tw_num(row.get(fields["change"]))
            if close is None or close <= 0 or chg is None:
                break
            prev = close - chg
            if prev <= 0:
                break
            out[secid] = {
                "name": (row.get(fields["name"]) or "").strip() or None,
                "prev_close": prev, "current": close,
                "change_pct": chg / prev * 100, "quote_time": qtime}
            break
    return out



# Yahoo chart as the JP/KR quote fallback (TrueNAV 1.2 QDII 适配,
# 2026-12-02): Eastmoney ulist 502s since 2026-12-01, so the five JP/KR
# names in the 968061 top-10 have no quote. One chart call per symbol
# across query1/query2 (same hosts + UA + 15s timeout as the HK/US
# Yahoo leg, verified live 2026-12-02: 7974.T 8612, 005930.KS 197900,
# 285A.T 10200, 000660.KS 1302000, 6098.T 17745). Only the latest
# trading day counts — a regularMarketTime from an earlier date is
# stale, never replayed as today's move. A failed fetch just leaves
# the symbol unquoted; the quality gate judges the rest. Yahoo is
# throttled often in production, so this leg only runs for secids
# ulist missed, and results ride the normal 45s quote cache plus the
# per-source breaker — no extra calls.
_YAHOO_EM_SUFFIX = {"176": ".T", "177": ".KS"}
_JP_KR_TZ = ZoneInfo("Asia/Tokyo")  # JST == KST, both UTC+9, no DST


def _yahoo_em_symbol(secid: str) -> Optional[str]:
    """Yahoo Finance symbol for a JP/KR Eastmoney secid (176.7974 ->
    7974.T, 177.005930 -> 005930.KS), or None for any other prefix.
    TW (178) stays on the TWSE leg; A/HK/US go through Sina/Yahoo by
    their own paths. Kept separate from _yahoo_symbol (trends/kline/
    MRF): those paths must not silently gain JP/KR coverage."""
    prefix, _, code = (secid or "").partition(".")
    suffix = _YAHOO_EM_SUFFIX.get(prefix)
    if not suffix or not code:
        return None
    return code.upper() + suffix


async def _fetch_yahoo_em_quotes(secids: list[str], today=None) -> dict:
    """Batch quotes for JP/KR Eastmoney secids (176.*/177.*) via Yahoo
    chart meta (regularMarketPrice / chartPreviousClose, previousClose
    as fallback). Returns {secid: {name, prev_close, current,
    change_pct, quote_time}} in the same shape as _fetch_em_quotes.
    A row is used only when regularMarketTime falls on `today` in the
    market timezone (UTC+9) — an older quote is expired and yields no
    quote, and a missing timestamp cannot prove freshness either.
    `today` is injectable for tests; production passes nothing."""
    out = {}
    if not secids:
        return out
    today = today or datetime.now(CN_TZ).date()
    qtime = datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")

    async def one(secid: str):
        ysym = _yahoo_em_symbol(secid)
        if not ysym:
            return secid, None
        for host in ("query1", "query2"):
            try:
                resp = await upstream_get(
                    f"https://{host}.finance.yahoo.com/v8/finance/chart/{ysym}"
                    "?range=1d&interval=1d",
                    timeout=15)
                found = (resp.json().get("chart") or {}).get("result")
                if not found:
                    continue
                meta = found[0].get("meta") or {}
                cur = _fnum(meta.get("regularMarketPrice"))
                prev = (_fnum(meta.get("chartPreviousClose"))
                        or _fnum(meta.get("previousClose")))
                if not cur or not prev or prev <= 0 or cur <= 0:
                    return secid, None
                rmt = meta.get("regularMarketTime")
                if not rmt:
                    return secid, None  # no timestamp: cannot prove fresh
                qdate = datetime.fromtimestamp(rmt, tz=_JP_KR_TZ).date()
                if qdate != today:
                    return secid, None  # expired: never replayed
                return secid, {"name": meta.get("shortName") or meta.get("longName"),
                               "prev_close": prev, "current": cur,
                               "change_pct": (cur - prev) / prev * 100,
                               "quote_time": qtime}
            except Exception:
                continue
        return secid, None

    for secid, quote in await asyncio.gather(*(one(s) for s in secids)):
        if quote:
            out[secid] = quote
    if out:
        print(f"[quotes] {sorted(out)} via yahoo-jpkr", flush=True)
    return out


def _sina_to_secid(sym: str) -> Optional[str]:
    """Eastmoney secid for a Sina HK/US symbol (hk00700 -> 116.00700,
    gb_nvda -> 105.NVDA). None for A-shares (sh/sz)."""
    if not sym:
        return None
    if sym.startswith("hk") and re.fullmatch(r"\d{5}", sym[2:]):
        return "116." + sym[2:]
    if sym.startswith("gb_") and len(sym) > 3:
        return "105." + sym[3:].upper()
    return None


async def _fetch_yahoo_quotes(symbols: list[str]) -> dict:
    """{sina_symbol: quote} for HK/US symbols from Yahoo chart meta
    (regularMarketPrice / chartPreviousClose), one chart call per symbol
    across query1/query2. Only used when Sina produced nothing for these
    symbols, so a Yahoo failure just leaves the stale cache in place."""
    async def one(sym: str):
        secid = _sina_to_secid(sym)
        ysym = _yahoo_symbol(secid) if secid else None
        if not ysym:
            return sym, None
        for host in ("query1", "query2"):
            try:
                resp = await upstream_get(
                    f"https://{host}.finance.yahoo.com/v8/finance/chart/{ysym}"
                    "?interval=1d&range=1d",
                    timeout=15)
                found = (resp.json().get("chart") or {}).get("result")
                if not found:
                    continue
                meta = found[0].get("meta") or {}
                cur = _fnum(meta.get("regularMarketPrice"))
                prev = _fnum(meta.get("chartPreviousClose"))
                if not cur or not prev or prev <= 0 or cur <= 0:
                    return sym, None
                rmt = meta.get("regularMarketTime")
                qtime = datetime.fromtimestamp(rmt, tz=CN_TZ).strftime(
                    "%Y-%m-%d %H:%M:%S") if rmt else None
                chg = (cur - prev) / prev * 100
                if sym.startswith("gb_"):
                    # Same holiday / stale rules as the Sina path: on a
                    # US holiday Yahoo also replays the last close with
                    # the previous session's change.
                    now_et = datetime.now(ET_TZ)
                    if now_et.date() in US_HOLIDAYS:
                        chg, cur = 0.0, prev
                    elif rmt:
                        qet = datetime.fromtimestamp(rmt, tz=ET_TZ).date()
                        if qet < _us_quote_ref_day(now_et):
                            chg, cur = 0.0, prev
                return sym, {"name": meta.get("shortName") or meta.get("longName"),
                             "prev_close": prev, "current": cur,
                             "change_pct": chg,
                             "quote_time": qtime}
            except Exception:
                continue
        return sym, None

    out = {}
    for sym, quote in await asyncio.gather(*(one(s) for s in symbols)):
        if quote:
            out[sym] = quote
    if out:
        print(f"[quotes] {sorted(out)} via yahoo", flush=True)
    return out


def _sina_request_symbol(sym: str) -> str:
    """Symbol as requested from hq.sinajs.cn. HK names must go out as
    rt_hk#####: the plain hk##### feed is the delayed/auction snapshot
    (live-verified 2026-12-17 09:49 from sj2: plain hk00939 stuck at
    the 09:20 auction print 9.875/-0.05% while rt_hk00939 carried
    09:49:28, 9.805/-0.76%, matching Tencent ifzq minute/qt; Tencent
    qt.gtimg.cn HK is ~15min delayed, 09:33 at 09:49). Same field
    layout either way; the rt_ prefix is stripped back to the cache
    key when parsing."""
    if sym.startswith("hk") and re.fullmatch(r"\d{5}", sym[2:]):
        return "rt_" + sym
    return sym


async def _refresh_quotes(symbols: list[str]) -> dict:
    """Fetch quotes (Sina for A/HK/US, Eastmoney ulist for JP/KR/TW secids,
    TWSE for TW, Yahoo chart for JP/KR secids ulist missed) and merge into
    the cache. Caller holds the lock."""
    symbols = sorted(set(symbols))
    if not symbols:
        return {}
    now = time.time()
    now_cn = datetime.now(CN_TZ)
    cached = _quote_cache["quotes"]
    sina_syms = [s for s in symbols if "." not in s]
    em_syms = [s for s in symbols if "." in s]
    quotes = {}
    if em_syms:
        # TW secids (178.*) go to TWSE/TPEx OpenAPI — ulist 502s and the
        # TW leg is now served officially. JP/KR stay on ulist, Yahoo
        # below only for the ones ulist missed.
        tw_syms = [s for s in em_syms if s.split(".", 1)[0] == "178"]
        if tw_syms:
            quotes.update(await _fetch_twse_quotes(tw_syms))
        other_em = [s for s in em_syms if s.split(".", 1)[0] != "178"]
        if other_em:
            quotes.update(await _fetch_em_quotes(other_em))
            # JP/KR secids ulist missed (502/throttle/partial) fall back
            # to Yahoo chart; ulist hits are never re-fetched.
            missing_jpkr = [s for s in other_em
                            if s.split(".", 1)[0] in ("176", "177")
                            and s not in quotes]
            if missing_jpkr:
                quotes.update(await _fetch_yahoo_em_quotes(missing_jpkr))
    if not sina_syms:
        _quote_cache.update(at=now, quotes=_bounded_quotes(cached, quotes))
        return {s: _quote_cache["quotes"][s] for s in symbols if s in _quote_cache["quotes"]}
    sina_failed = False
    # Chunked (SINA_QUOTE_CHUNK): a single ~900-symbol URL gets
    # truncated/throttled upstream and the missing HK/US symbols
    # silently degrade to delayed Yahoo quotes (2026-12-15).
    for _ci in range(0, len(sina_syms), SINA_QUOTE_CHUNK):
        chunk = sina_syms[_ci:_ci + SINA_QUOTE_CHUNK]
        try:
            resp = await upstream_get("https://hq.sinajs.cn/list=" + ",".join(_sina_request_symbol(c) for c in chunk), referer="https://finance.sina.com.cn/")
            text = resp.content.decode("gbk", errors="replace")
            for line in text.splitlines():
                m = re.match(r'var hq_str_(\w+)="(.*)";', line.strip())
                if not m:
                    continue
                sym, fields = m.group(1), m.group(2).split(",")
                if sym.startswith("rt_hk"):
                    sym = sym[3:]  # rt_hk##### -> hk##### cache key
                try:
                    if sym.startswith("gb_"):
                        # US layout (verified 2026-11-19): 0=name,1=current,2=change%,3=Beijing datetime,26=prev close
                        # Extended hours (verified 2026-11-20): 21=ext price,24=ext timestamp; see us_quote_with_ext
                        quotes[sym] = us_quote_with_ext(fields)
                    elif sym.startswith("hk"):
                        # HK layout (verified 2026-11-19, rt_hk realtime
                        # re-verified 2026-12-17): 0=EN name,1=CN name,2=open,3=prev close,
                        # 4=high,5=low,6=current,7=change,8=change%,17=date,18=time
                        prev, cur = float(fields[3]), float(fields[6])
                        if cur <= 0 and prev > 0:
                            cur = prev  # pre-open current=0 -> prev close (0 change)
                        chg = (cur - prev) / prev * 100 if prev else 0.0
                        # Stale-date check only (no HK holiday table — HK
                        # trades on some CN holidays; see _cn_market_open).
                        try:
                            qd = datetime.strptime(fields[17], "%Y-%m-%d").date()
                            if qd < _cn_quote_ref_day(now_cn):
                                chg, cur = 0.0, prev
                        except (ValueError, IndexError):
                            pass
                        quotes[sym] = {"name": fields[1], "prev_close": prev, "current": cur,
                                       "change_pct": chg,
                                       "quote_time": f"{fields[17]} {fields[18]}" if len(fields) > 18 else None}
                    else:
                        # A-share layout: 0=name,1=open,2=prev close,3=current,30=date,31=time
                        prev, cur = float(fields[2]), float(fields[3])
                        if cur <= 0 and prev > 0:
                            cur = prev  # pre-open current=0 -> prev close (0 change)
                        chg = (cur - prev) / prev * 100 if prev else 0.0
                        if now_cn.date() in CN_HOLIDAYS:
                            # A-share holiday: same replay as US holidays —
                            # Sina carries the last close with the previous
                            # session's change. Carry the close, no move.
                            chg, cur = 0.0, prev
                        else:
                            try:
                                qd = datetime.strptime(fields[30], "%Y-%m-%d").date()
                                if qd < _cn_quote_ref_day(now_cn):
                                    chg, cur = 0.0, prev
                            except (ValueError, IndexError):
                                pass
                        quotes[sym] = {"name": fields[0], "prev_close": prev, "current": cur,
                                       "change_pct": chg,
                                       "quote_time": f"{fields[30]} {fields[31]}" if len(fields) > 31 else None}
                except (ValueError, IndexError):
                    continue
        except Exception:
            sina_failed = True
    # HK symbols the realtime rt_hk feed produced nothing for retry on
    # the plain hk feed (delayed/auction snapshot — stale, but a real
    # print beats no quote; Yahoo below is the last resort).
    missing_hk = [s for s in sina_syms
                  if s not in quotes and s.startswith("hk")]
    for _ci in range(0, len(missing_hk), SINA_QUOTE_CHUNK):
        chunk = missing_hk[_ci:_ci + SINA_QUOTE_CHUNK]
        try:
            resp = await upstream_get("https://hq.sinajs.cn/list=" + ",".join(chunk), referer="https://finance.sina.com.cn/")
            text = resp.content.decode("gbk", errors="replace")
            for line in text.splitlines():
                m = re.match(r'var hq_str_(\w+)="(.*)";', line.strip())
                if not m:
                    continue
                sym, fields = m.group(1), m.group(2).split(",")
                if sym not in chunk:
                    continue
                try:
                    prev, cur = float(fields[3]), float(fields[6])
                    if cur <= 0 and prev > 0:
                        cur = prev
                    chg = (cur - prev) / prev * 100 if prev else 0.0
                    try:
                        qd = datetime.strptime(fields[17], "%Y-%m-%d").date()
                        if qd < _cn_quote_ref_day(now_cn):
                            chg, cur = 0.0, prev
                    except (ValueError, IndexError):
                        pass
                    quotes[sym] = {"name": fields[1], "prev_close": prev,
                                   "current": cur, "change_pct": chg,
                                   "quote_time": f"{fields[17]} {fields[18]}" if len(fields) > 18 else None}
                except (ValueError, IndexError):
                    continue
        except Exception:
            sina_failed = True
    # A-share symbols Sina produced nothing for (hard failure, or empty
    # lines under throttling) fall back to fuyao snapshot (v1.4.8). HK/US
    # have no fuyao coverage and fall back to Yahoo chart quotes instead.
    if FUYAO_ENABLED:
        missing_a = [s for s in sina_syms
                     if s not in quotes and re.fullmatch(r"(sh|sz)\d{6}", s)]
        if missing_a:
            quotes.update(await fetch_snapshot_fuyao(missing_a))
    missing_hk_us = [s for s in sina_syms
                     if s not in quotes and (s.startswith("hk") or s.startswith("gb_"))]
    if missing_hk_us:
        try:
            quotes.update(await _fetch_yahoo_quotes(missing_hk_us))
        except Exception:
            pass
    if quotes or not sina_failed:
        _quote_cache.update(at=now, quotes=_bounded_quotes(cached, quotes))
    return {s: _quote_cache["quotes"][s] for s in symbols if s in _quote_cache["quotes"]}


def _schedule_quote_refresh(symbols: list[str]) -> None:
    """Kick off a background quote refresh unless one is already running."""
    global _quote_refresh_task
    if _quote_refresh_task is not None and not _quote_refresh_task.done():
        return

    async def _run():
        async with _quote_refresh_lock:
            await _refresh_quotes(symbols)

    _quote_refresh_task = asyncio.create_task(_run())


async def fetch_quotes(symbols: list[str]) -> dict:
    """Return {symbol: {name, prev_close, current, change_pct, quote_time}}.

    Stale-while-revalidate: complete-but-expired cache is served immediately
    and refreshed in the background; only a cache missing symbols blocks on
    the upstream fetch (deduped via _quote_refresh_lock).
    """
    symbols = sorted(set(symbols))
    if not symbols:
        return {}
    cached = _quote_cache["quotes"]
    have_all = all(s in cached for s in symbols)
    if have_all:
        if time.time() - _quote_cache["at"] >= QUOTE_TTL:
            _schedule_quote_refresh(symbols)
        return {s: cached[s] for s in symbols}
    async with _quote_refresh_lock:
        # Another coroutine may have refreshed while we waited for the lock.
        cached = _quote_cache["quotes"]
        if all(s in cached for s in symbols) and time.time() - _quote_cache["at"] < QUOTE_TTL:
            return {s: cached[s] for s in symbols}
        return await _refresh_quotes(symbols)


def quotes_stale() -> bool:
    """True when the quote cache is past TTL (served stale or never filled)."""
    return time.time() - _quote_cache["at"] >= QUOTE_TTL


# ---------------------------------------------------------------- stock minute trends
# Eastmoney trends2 minute data per stock; the intraday fund curve is
# computed from holdings' minute closes (replaces snapshot recording,
# v1.2.0). Verified 2026-11-20: data.preClose present; rows are
# "YYYY-MM-DD HH:MM,open,close,high,low,vol,amount,avg" in Beijing time.
TRENDS_TTL = 900            # seconds, DB cache for today's session.
                            # Base-curve mechanism (2026-12-18, Tristan):
                            # the background rotation refreshes every
                            # tracked holding's minute trends once per
                            # 15 minutes (1/15 slice per minute tick,
                            # slices 10->15 on 2026-12-21 to cut the
                            # Tencent rate ~70 -> ~53/min; own points
                            # fill the longer tail),
                            # see _trends_warm_once), and the recorder
                            # stores a fund-level estimate point every
                            # minute from the batch quotes
                            # (fund_minute_points) to fill the tail
                            # after the base curve's last point. Page
                            # reads therefore serve the DB cache for
                            # up to 15 minutes instead of refetching
                            # one Tencent request per holding on open;
                            # the merged series (base + own tail +
                            # live final point) stays minute-fresh.
_TRENDS_ROTATION_SLICES = 15   # one slice per tick -> full cycle 15min
_TRENDS_ROTATION_TICK = 60     # seconds between rotation slices
_FUND_MINUTE_POINT_KEEP_DAYS = 5  # own points kept ~5 days, then pruned
TRENDS_TTL_OFF = 1800       # seconds, DB cache outside trading windows (v1.4.0)
TRENDS_FAIL_BACKOFF = 120   # seconds, per-secid upstream failure backoff
                            # (900 in v1.4.0; with a realtime primary a
                            # 15min blind spot after one transient
                            # failure recreates the delay being fixed)
TRENDS_NO_DATA_BACKOFF = 24 * 3600
                            # seconds, per-secid backoff after a
                            # definitive short payload (Tencent
                            # answered for today with 0-1 minute
                            # points: convertible/pure bonds and other
                            # securities with no minute data). Retrying
                            # every rotation turn (x2 attempts
                            # plus Eastmoney/Yahoo fallbacks) was ~463
                            # secids of pure load on 2026-12-18 and
                            # helped trip Tencent WAF 501s; retry next
                            # day instead (a halted stock resumes, a
                            # bond stays excluded by code class below).
_TRENDS_FUTURE_TOLERANCE = 120
                            # seconds; a minute point stamped more
                            # than this ahead of now is a pre-open
                            # full-day template point, never real data


def _in_trading_window(now: Optional[datetime] = None) -> bool:
    """True during CN day session (trading days 09:15-16:30
    Asia/Shanghai) or the US session as seen from Beijing (21:00-05:00;
    the after-midnight part belongs to the previous weekday's US
    session, so Tue-Sat 00:00-05:00 counts). On US early-close days the
    session ends 13:00 ET, so the after-midnight leg ends 02:00 Beijing.
    Holiday sessions don't count on either leg: the ET date of the US
    session in question must be a US trading day. Weekends outside
    that: False."""
    now = now or datetime.now(CN_TZ)
    mins = now.hour * 60 + now.minute
    wd = now.weekday()  # Mon=0 .. Sun=6
    if _is_cn_trading_day(now.date()) and 9 * 60 + 15 <= mins <= 16 * 60 + 30:
        return True
    et_date = now.astimezone(ET_TZ).date()
    if _is_us_trading_day(et_date):
        if wd < 5 and mins >= 21 * 60:
            return True
        if 1 <= wd <= 5 and mins <= 5 * 60:
            if et_date in US_EARLY_CLOSE:
                close_cn = datetime(
                    et_date.year, et_date.month, et_date.day, 13, 0,
                    tzinfo=ET_TZ).astimezone(CN_TZ)
                return now < close_cn
            return True
    return False


def _trends_ttl(now: Optional[datetime] = None) -> int:
    """Trends cache TTL: 900s in trading windows (the rotation cycle;
    own minute points fill the tail), 1800s outside."""
    return TRENDS_TTL if _in_trading_window(now) else TRENDS_TTL_OFF


def _warm_interval(now: Optional[datetime] = None) -> int:
    """Trends rotation tick: 60s in trading windows (one 1/15 slice of
    all tracked holdings per tick, so each secid is force-refreshed
    about every 15 minutes = TRENDS_TTL), 900s outside. This replaces
    the old active-users-only 60s warm: covering everyone every minute
    burst Tencent into WAF throttling, while the slice rotation plus
    per-minute own points keeps every fund's curve minute-fresh at a
    bounded upstream rate (~1/15 of holdings per minute, 4-wide)."""
    return _TRENDS_ROTATION_TICK if _in_trading_window(now) else 900
TRENDS_REF = "https://quote.eastmoney.com/"
# Eastmoney trends2 hosts tried in order (v1.4.4): push2his primary,
# push2delay alternate (same API/format incl. preClose, verified
# 2026-11-23) when the primary throttles the server IP. Env override
# for testing, e.g. TRENDS_HOSTS=push2delay.
TRENDS_HOSTS = [h.strip() for h in os.environ.get(
    "TRENDS_HOSTS", "push2his,push2delay").split(",") if h.strip()]
# 12, not 5 (2026-12-15): a Tencent minute call takes ~1.5s, so at
# sem=5 a cold /api/history/today over ~60 unique holdings ran ~12
# serial waves and the page took half a minute to draw curves. The
# global upstream cap (_UPSTREAM_MAX_CONC=20) still bounds total HTTP.
_trends_sem = asyncio.Semaphore(12)
# Tencent minute API narrow gate (4-wide, 120/分钟）参数在登记表
# tencent 一行（2026-12-15 实测 12-wide 被 WAF 限到 ~20% 成功），
# 由 upstream_get 统一放行。
_TENCENT_TRENDS_ATTEMPTS = 2      # one retry on transient failure
_TENCENT_TRENDS_RETRY_BACKOFF = 0.6  # seconds (+ jitter), sem released
# Warm-loop tasks additionally cap at 4 concurrent so background warming
# can never occupy all _trends_sem slots ahead of a page request.
_trends_warm_sem = asyncio.Semaphore(4)
_trends_fail_until: dict = {}   # secid -> ts until which upstream calls are skipped
_us_prefix_cache: dict = {}     # ticker -> working Eastmoney prefix (105/106/107)
_secid_fail_at: dict = {}       # holding code -> last all-prefixes-failed ts
_market_map_cache: dict = {}    # fund code -> (market map, ts)


def _secid_candidates(code: str, market_map: Optional[dict]) -> list:
    """Ordered Eastmoney secid candidates for a holding code (verified
    2026-11-20): SH 6xxxxx/900xxx B-shares, 5xxxxx ETF/LOF and 11xxxx
    convertibles -> 1.; SZ 0/3, 15/16xxxx ETF/LOF and 12xxxx
    convertibles -> 0.; BJ 4/8 and 920xxx -> 0.; HK 5-digit -> 116.;
    US alpha -> pingzhongdata prefix (105 NASDAQ / 106 NYSE / 107
    AMEX) or try 105, 106, 107 in order."""
    c = (code or "").strip().upper()
    if re.fullmatch(r"\d{6}", c):
        if c[0] in "65" or c.startswith("11"):
            return [f"1.{c}"]  # SH stocks/ETF/convertibles
        if c[0] == "9":
            return [f"0.{c}", f"1.{c}"] if c.startswith("92") else [f"1.{c}"]
        # 0/3 Shenzhen stocks, 12xxxx convertibles, 15/16xxxx ETF/LOF,
        # 4/8 Beijing
        return [f"0.{c}"]
    if re.fullmatch(r"\d{5}", c):
        return [f"116.{c}"]
    if re.fullmatch(r"[A-Z][A-Z0-9.\-]*", c):
        known = _us_prefix_cache.get(c)
        if known:
            return [f"{known}.{c}"]
        pref = (market_map or {}).get(c)
        if pref in ("105", "106", "107"):
            return [f"{pref}.{c}"]
        return [f"{p}.{c}" for p in ("105", "106", "107")]
    return []


# ---------------------------------------------------------------- JP/KR/TW via Eastmoney
# Sina has no JP/KR/TW quotes, so those holdings use Eastmoney directly
# (ulist quotes + trends2 minute data, v1.2.0). Secid prefixes verified
# 2026-11-20 via the suggest API: JP=176, KR=177, TW=178. Holding codes
# come in three shapes: ISIN (JP3236330001), bare local codes (TW 2330,
# KR 005930 — the latter indistinguishable from A-share codes by shape),
# and pingzhongdata stockCodesNew gives NO numeric prefix for any of them.
# Resolution is therefore name-based via the suggest API, DB-cached.
EM_TYPE_BY_COUNTRY = {"JP": "日股", "KR": "韩股", "TW": "台股"}
EM_PREFIX_BY_TYPE = {"日股": "176", "韩股": "177", "台股": "178"}
_ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}\d$")


def _bare_foreign(code: str, market_map: Optional[dict]) -> bool:
    """True when pingzhongdata lists this 6-digit code WITHOUT an A-share
    0./1. prefix — i.e. it is a KR local code (005930), not an A-share."""
    c = (code or "").strip().upper()
    return bool(market_map) and re.fullmatch(r"\d{6}", c) and c in market_map \
        and market_map[c] is None


def _em_want_types(code: str, market_map: Optional[dict]) -> Optional[list]:
    """Eastmoney SecurityTypeNames to accept for this holding, or None when
    the holding is not a JP/KR/TW candidate."""
    c = (code or "").strip().upper()
    if _ISIN_RE.match(c):
        t = EM_TYPE_BY_COUNTRY.get(c[:2])
        return [t] if t else None
    if re.fullmatch(r"\d{4}[A-Z]?", c):
        return ["日股", "台股"]  # 4-char local code: JP (7203/285A) or TW (2330)
    if _bare_foreign(c, market_map):
        return ["韩股"]
    return None


_PREFERRED_SHARE_RE = re.compile(r"优先|preferred|\bpref\b", re.I)


def _norm_stock_name(s: str) -> str:
    """Name key for exact matching: lowercased, all spaces/punctuation
    stripped (CJK kept). "Samsung Electronics" and "SamsungElectronics"
    are the same name; "Samsung Electronics Preferred" is not."""
    return re.sub(r"[^\w]", "", (s or "").lower(), flags=re.UNICODE)


def _name_exact(holding_name: str, cand_name: str) -> bool:
    a, b = _norm_stock_name(holding_name), _norm_stock_name(cand_name)
    return bool(a and b) and a == b


def _name_match(holding_name: str, cand_name: str) -> bool:
    """Exact match, or a prefix match that is not a preferred share.
    A bare prefix match mis-resolves Samsung Electronics (005930 common)
    to its preferred listing (005935, "Samsung Electronics Preferred" /
    "三星电子优先股") whenever the preferred row comes first — verified
    live 2026-12-01 via the suggest API."""
    a, b = (holding_name or "").strip(), (cand_name or "").strip()
    if not a or not b:
        return False
    if a == b or _name_exact(a, b):
        return True
    if _PREFERRED_SHARE_RE.search(cand_name) or _PREFERRED_SHARE_RE.search(holding_name):
        return False
    return a.startswith(b) or b.startswith(a)


async def _suggest_stock_secid(code: str, name: str, want_types: list) -> Optional[str]:
    """Resolve a JP/KR/TW holding to an Eastmoney secid via the suggest
    API. ISINs are not searchable (verified empty), so search by stock
    name with progressive shortening; bare local codes are also tried as
    the query. A row is accepted only when its SecurityTypeName is in
    want_types and its name matches the holding name (exact first, then
    prefix — preferred shares never match a common-share name)."""
    from urllib.parse import quote
    queries = []
    c = (code or "").strip().upper()
    if re.fullmatch(r"\d{4}[A-Z]?|\d{6}", c):
        queries.append(c)
    n = (name or "").strip()
    if n:
        queries.append(n)
        s = n
        while len(s) > 2:
            s = s[:-1]
            if s not in queries:
                queries.append(s)
    for q in queries:
        try:
            resp = await upstream_get(
                "https://searchapi.eastmoney.com/api/suggest/get?input=" + quote(q) +
                f"&type=14&count=10&token={SUGGEST_TOKEN}",
                referer="https://quote.eastmoney.com/", timeout=10)
            rows = (resp.json().get("QuotationCodeTable") or {}).get("Data") or []
            # Two passes per query: exact names first, then prefix
            # matches (preferred shares excluded inside _name_match).
            # A single prefix pass returns whichever row the API lists
            # first — for Samsung that was the 005935 preferred share.
            for matcher in (_name_exact, _name_match):
                for r in rows:
                    qid = str(r.get("QuoteID") or "")
                    if str(r.get("SecurityTypeName") or "") in want_types and \
                            re.fullmatch(r"(176|177|178)\..+", qid) and \
                            matcher(n, str(r.get("Name") or "")):
                        return qid
        except Exception:
            continue
    return None


async def resolve_em_secid(code: str, name: Optional[str],
                           market_map: Optional[dict]) -> Optional[str]:
    """Eastmoney secid for a JP/KR/TW holding, DB-cached in em_secid_map
    (keyed by holding code). Failures are cached and retried after a day."""
    c = (code or "").strip().upper()
    want = _em_want_types(c, market_map)
    if not want:
        return None
    with db() as conn:
        row = conn.execute(
            "SELECT secid, fetched_at FROM em_secid_map WHERE code=?", (c,)).fetchone()
    if row and row["secid"]:
        return row["secid"]
    if row and time.time() - row["fetched_at"] < 86400:
        return None
    secid = await _suggest_stock_secid(c, name or "", want)
    with db() as conn:
        conn.execute(
            "INSERT INTO em_secid_map(code, name, secid, fetched_at) VALUES(?,?,?,?) "
            "ON CONFLICT(code) DO UPDATE SET name=excluded.name, "
            "secid=excluded.secid, fetched_at=excluded.fetched_at",
            (c, name, secid, time.time()))
    return secid


async def holding_quote_symbol(h: dict, market_map: Optional[dict]) -> Optional[str]:
    """Quote-cache symbol for one holding: Sina symbol for A/HK/US, or the
    Eastmoney secid (contains '.') for JP/KR/TW, or None. Holdings with a
    known market (overseas archive) build the symbol directly from
    code + market — no suggest lookup, so a 4-digit TW code (2330) can
    never resolve to its JP namesake and a KR code never falls through
    to a bogus sz-prefixed Sina symbol."""
    market = (h.get("market") or "").upper() or None
    if market:
        return _overseas_quote_symbol(h["code"], market)
    if _em_want_types(h["code"], market_map):
        return await resolve_em_secid(h["code"], h.get("name"), market_map)
    return to_sina_symbol(h["code"])



# A-share code classes that actually trade with minute data on
# Tencent/Eastmoney: stocks (00/30/60/68, BJ 43/83/87/88/920, B-shares
# 200/900), indexes (000/399) and exchange funds (15/16/18 SZ,
# 50/51/56/58 SH incl. ETFs, LOFs and REITs 180/508). Everything else
# in a holdings list -- pure bonds (01/02/10/12/13...), convertibles
# (11 SH / 12 SZ), repos (20) and other bond-market codes -- has no
# Tencent minute series: the minute query answers today with 0 points
# every time. Those holdings must never enter the trends rotation
# (2026-12-18: 463 such secids, 7570 short-payload logs, Tencent 501
# circuit 15:47-16:12). Feeder tracking indexes and bond-proxy ETFs
# are secid entries, not holdings, and are never filtered by this:
# 511380/511260 etc. are 51-prefix ETFs with real minute data, and a
# feeder index secid (1.000300, 2.xxxxxx CSI, 116.xxxxx) keeps its
# fetch -- the short-payload backoff below bounds it if it truly has
# no minute data (e.g. a bond index).
_A_MINUTE_PREFIX2 = {"00", "15", "16", "18", "30", "43", "50", "51",
                     "56", "58", "60", "68", "83", "87", "88"}
_A_MINUTE_PREFIX3 = {"200", "302", "399", "900", "920"}


def _a_share_code_has_minute_data(code: str) -> bool:
    c = (code or "").strip().upper()
    return bool(re.fullmatch(r"\d{6}", c)) and \
        (c[:2] in _A_MINUTE_PREFIX2 or c[:3] in _A_MINUTE_PREFIX3)


def _holding_has_minute_data(code: str, market_map: Optional[dict] = None,
                             market: Optional[str] = None) -> bool:
    """True when a holding can have a minute-trends series at all.

    Known-market holdings (overseas archive) and JP/KR/TW candidates
    resolve to exact listings with Eastmoney minute data; HK 5-digit
    and US alpha tickers have Tencent/Yahoo minute data; A-share
    6-digit codes only for the traded classes above. 7-digit bond
    codes, bond/convertible 6-digit codes and unresolvable shapes
    return False so no warm/rotation/series path ever spends an
    upstream request on them."""
    c = (code or "").strip().upper()
    m = (market or "").strip().upper()
    if m in ("JP", "KR", "TW", "HK", "US"):
        return bool(c)
    if m == "A":
        return _a_share_code_has_minute_data(c)
    if _em_want_types(c, market_map):
        return True    # JP/KR/TW listing via Eastmoney secid
    if re.fullmatch(r"\d{6}", c):
        return _a_share_code_has_minute_data(c)
    if re.fullmatch(r"\d{5}", c):
        return True    # HK
    if re.fullmatch(r"[A-Z][A-Z0-9.\-]*", c):
        return True    # US ticker
    return False


def _holding_market(code: str, market_map: Optional[dict] = None,
                    market: Optional[str] = None) -> Optional[str]:
    """A/HK/US/JP/KR/TW for rotation session filtering, else None
    (unknown markets stay in the pool -- fail open)."""
    c = (code or "").strip().upper()
    m = (market or "").strip().upper()
    if m in ("A", "HK", "US", "JP", "KR", "TW"):
        return m
    want = _em_want_types(c, market_map)
    if want:
        return {"\u65e5\u80a1": "JP", "\u97e9\u80a1": "KR",
                "\u53f0\u80a1": "TW"}.get(want[0])
    if re.fullmatch(r"\d{6}", c):
        return "A"
    if re.fullmatch(r"\d{5}", c):
        return "HK"
    if re.fullmatch(r"[A-Z][A-Z0-9.\-]*", c):
        return "US"
    return None


class _ShortTrendsPayload(RuntimeError):
    """Tencent answered for today\'s session with 0-1 minute points:
    definitive no-minute-data for this secid today (not a transient
    failure). Never retried immediately; the caller backs the secid
    off for TRENDS_NO_DATA_BACKOFF after the fallbacks also yield
    nothing."""


def _usable_trends_payload(secid: str, date_str: str,
                           payload: Optional[dict],
                           fetched_at: Optional[float] = None,
                           now_ts: Optional[float] = None) -> Optional[dict]:
    """Cleaned trends payload, or None when it cannot be date_str\'s
    base curve.

    2026-12-18: 14 rows fetched pre-open (04:47-04:59) held a
    full-day template (lunch-break points, last point 15:00 in the
    future); stale_ok served them all day, the future tail blocked
    every own-minute-point merge, and the secids were not in the
    rotation pool so nothing ever refreshed them. Guards, applied on
    both write and read so existing poison rows self-clean:
    - an A/HK/CSI row fetched before the 09:30 open on its own date
      cannot contain that session\'s data -- reject it whole (the
      trimmed morning template would otherwise pass as flat data);
    - points stamped in the future (beyond tolerance) are template
      points -- drop them;
    - lunch-break points are fake (A 11:31-12:59, HK 12:01-12:59,
      JP 10:31-11:29 Beijing; Yahoo forward-fills nulls across
      lunch, Eastmoney templates fill it) -- drop them, keeping the
      11:30/12:00 and 13:00 endpoints.
    US/JP/KR/TW secids keep their own session shapes (future trim
    only, plus JP lunch above)."""
    if not payload or not payload.get("points"):
        return None
    prefix = (secid or "").split(".", 1)[0]
    if fetched_at and prefix in ("0", "1", "2", "116"):
        fetched_cn = datetime.fromtimestamp(fetched_at, CN_TZ)
        if fetched_cn.strftime("%Y-%m-%d") == date_str and \
                fetched_cn.weekday() < 5 and \
                fetched_cn.hour * 60 + fetched_cn.minute < 570:
            return None
    now = time.time() if now_ts is None else now_ts
    points = []
    for pt in payload["points"]:
        try:
            ts, close = int(pt[0]), pt[1]
        except (TypeError, ValueError, IndexError):
            continue
        if ts > now + _TRENDS_FUTURE_TOLERANCE:
            continue
        if prefix in ("0", "1", "2", "116", "176"):
            cn_dt = datetime.fromtimestamp(ts, CN_TZ)
            mins = cn_dt.hour * 60 + cn_dt.minute
            if prefix == "116":
                if 720 < mins < 780:
                    continue
            elif prefix == "176":
                if 630 < mins < 690:
                    continue
            elif 690 < mins < 780:
                continue
        points.append([ts, close])
    if not points:
        return None
    points.sort()
    return {**payload, "points": points}


def _tencent_code(secid: str) -> Optional[str]:
    """Tencent (gtimg) symbol for an Eastmoney secid, or None when Tencent
    has no equivalent (JP/KR/TW 176/177/178, CSI indices 2.)."""
    prefix, _, code = secid.partition(".")
    if prefix == "1":
        return "sh" + code
    if prefix == "0":
        return "sz" + code
    if prefix == "116":
        return "hk" + code
    if prefix in ("105", "106", "107"):
        return "us" + code.upper()
    return None


def _yahoo_symbol(secid: str) -> Optional[str]:
    """Yahoo Finance symbol for an Eastmoney secid, or None when Yahoo
    has no reliable equivalent (TW 178, CSI indices 2.,
    Beijing 4/8/92 under prefix 0.; JP/KR 176/177 map in
    _yahoo_em_symbol, quotes only). US: bare ticker with Yahoo's dash
    convention (BRK.B -> BRK-B); HK: 4-digit padded + .HK (00700 ->
    0700.HK, 09988 -> 9988.HK); SH 1. -> .SS; SZ 0/3 under 0. -> .SZ."""
    prefix, _, code = secid.partition(".")
    if prefix in ("105", "106", "107"):
        return code.upper().replace(".", "-")
    if prefix == "116":
        return code.lstrip("0").zfill(4) + ".HK"
    if prefix == "1":
        return code + ".SS"
    if prefix == "0" and (code[:1] in ("0", "3")
                           or code[:2] in ("12", "15", "16")):
        return code + ".SZ"
    return None


async def _fetch_tencent_trends_once(secid: str, date_str: str,
                                     tcode: str) -> Optional[dict]:
    """One Tencent minute-trends attempt (no gate/retry — see wrapper).

    Raises on transport/HTTP/payload failure so the wrapper can log and
    retry; returns None only for legitimately-unusable answers (stale
    session date, US placeholder row) where a retry cannot help."""
    resp = await upstream_get(
        f"https://ifzq.gtimg.cn/appstock/app/minute/query?code={tcode}",
        referer="https://gu.qq.com/", timeout=10)
    node = (resp.json().get("data") or {}).get(tcode) or {}
    if not node:
        raise RuntimeError("empty tencent trends payload")
    node_date = (node.get("data") or {}).get("date") or ""
    if node_date and node_date != date_str.replace("-", ""):
        return None    # stale session (weekend/holiday): rows carry no
                       # per-row date, serving them would misdate points
    rows = ((node.get("data") or {}).get("data")) or []
    qt = ((node.get("qt") or {}).get(tcode)) or []
    pre_close = _fnum(qt[4]) if len(qt) > 4 else None
    is_us = tcode.startswith("us")
    points = []
    for line in rows:
        parts = line.split()
        if len(parts) < 2 or len(parts[0]) != 4:
            continue
        try:
            hh, mm = int(parts[0][:2]), int(parts[0][2:])
            close = float(parts[1])
        except ValueError:
            continue
        if is_us:
            dt = datetime.strptime(date_str, "%Y-%m-%d").replace(
                hour=hh, minute=mm, tzinfo=ET_TZ)
            ts = int(dt.timestamp())
            if ts > time.time() + 3600:
                ts -= 86400
        else:
            ts = int(datetime.strptime(f"{date_str} {hh:02d}:{mm:02d}",
                                       "%Y-%m-%d %H:%M")
                     .replace(tzinfo=CN_TZ).timestamp())
        points.append([ts, close])
    if len(points) < 10 and is_us:
        return None  # Tencent US placeholder outside US hours
    if len(points) < 2:
        # A/HK: 2-9 points is a legit early session (09:31-09:39) or a
        # sparse illiquid name -- node_date already proved it is today's
        # session, so serve it; rejecting <10 kept the curve empty for
        # the first ~10 minutes (2026-12-16). 0-1 points (convertible
        # bonds have no Tencent minute data) still falls back.
        raise _ShortTrendsPayload(
            f"short tencent trends payload: {len(points)} points")
    points.sort()
    print(f"[trends] {secid} via tencent", flush=True)
    return {"pre_close": pre_close, "points": points}


async def _fetch_tencent_trends(secid: str, date_str: str) -> Optional[dict]:
    """Minute closes from Tencent (A/HK realtime primary since
    2026-12-15; Eastmoney fallback before that, v1.4.0). Tencent's
    minute query only serves the current session, so callers must
    restrict this to date_str == today. Rows are "HHMM price vol amt"
    with no date; A/HK times are Beijing time, US times are ET
    (converted via ET_TZ, shifted back a day when they land in the
    future, i.e. the previous US session). pre_close comes from qt[4]
    (verified 2026-11-23 against Sina prev_close for
    600519/688137/301080). Payloads with fewer than 10 points are
    rejected (Tencent US returns a single placeholder row outside US
    hours). Host is bare ifzq.gtimg.cn: web.ifzq.gtimg.cn returns a
    Tencent WAF 501 page from s-sj2 (verified 2026-12-15; bare host
    serves the identical payload).

    Production 2026-12-15: single calls succeeded but the 12-wide
    warm burst was WAF-throttled to ~20% success, silently (the
    exception was swallowed by the caller), and the rest fell back to
    15min-delayed Yahoo. So: a dedicated 4-wide semaphore, one retry
    after a short jittered backoff (semaphore released while waiting),
    and one log line per failed attempt with exception type + HTTP
    status. Returns None after the final failure (caller falls back
    to Eastmoney/Yahoo unchanged), except a definitive short payload
    (0-1 points for today), which raises _ShortTrendsPayload without
    retrying so the caller can apply the 24h no-data backoff."""
    tcode = _tencent_code(secid)
    if not tcode:
        return None
    for attempt in range(1, _TENCENT_TRENDS_ATTEMPTS + 1):
        try:
            return await _fetch_tencent_trends_once(secid, date_str, tcode)
        except _ShortTrendsPayload:
            # Definitive no-minute-data today: a retry doubles the
            # wasted request and cannot help. Propagate so the caller
            # can apply the 24h no-data backoff once its fallbacks
            # also yield nothing (2026-12-18: short payloads were
            # retried, then Eastmoney/Yahoo, every rotation turn).
            print(f"[trends] {secid} tencent short payload "
                  f"(no minute data, not retried)", flush=True)
            raise
        except Exception as e:
            status = getattr(getattr(e, "response", None),
                             "status_code", None)
            print(f"[trends] {secid} tencent attempt "
                  f"{attempt}/{_TENCENT_TRENDS_ATTEMPTS} failed: "
                  f"{type(e).__name__}"
                  f"{f' status={status}' if status else ''}: {e}",
                  flush=True)
            if attempt >= _TENCENT_TRENDS_ATTEMPTS or \
                    isinstance(e, _upstream_reg.UpstreamSuppressed):
                return None
            backoff = _TENCENT_TRENDS_RETRY_BACKOFF
            await asyncio.sleep(backoff + random.uniform(0, backoff / 2))
    return None

async def _fetch_yahoo_trends(secid: str, date_str: str) -> Optional[dict]:
    """Minute closes from the Yahoo Finance chart API as a
    non-Eastmoney fallback (v1.4.5). s-sj2's IP is throttled on both
    Eastmoney trends hosts (502/empty) and Tencent's US minute data is
    a single point, so US curves need this path; Yahoo also covers HK
    and A-shares. range=1d serves the current/last session only, so
    callers must restrict this to date_str == today (same restriction
    as Tencent). Timestamps are absolute unix seconds (no tz
    conversion needed); null closes (lunch breaks, halts) are
    forward-filled and leading nulls dropped. pre_close from
    meta.chartPreviousClose (verified 2026-11-23: NVDA 125.53 and
    600519.SS 1485.75 both match Eastmoney/Tencent prev close)."""
    symbol = _yahoo_symbol(secid)
    if not symbol:
        return None
    result = None
    for host in ("query1", "query2"):
        try:
            resp = await upstream_get(
                f"https://{host}.finance.yahoo.com/v8/finance/chart/{symbol}"
                "?interval=1m&range=1d&includePrePost=false",
                timeout=8)
            found = (resp.json().get("chart") or {}).get("result")
            if found:
                result = found[0]
                break
        except Exception:
            continue
    if not result:
        return None
    meta = result.get("meta") or {}
    pre_close = _fnum(meta.get("chartPreviousClose")) or _fnum(meta.get("previousClose"))
    timestamps = result.get("timestamp") or []
    quote = ((result.get("indicators") or {}).get("quote") or [{}])[0]
    closes = quote.get("close") or []
    points = []
    last = None
    for ts, close in zip(timestamps, closes):
        c = _fnum(close)
        if c is None:
            if last is None:
                continue    # leading nulls: no price yet this session
            c = last
        last = c
        points.append([int(ts), c])
    if len(points) < 2:
        return None
    points.sort()
    print(f"[trends] {secid} via yahoo", flush=True)
    return {"pre_close": pre_close, "points": points}


async def _fetch_stock_trends_once(secid: str, date_str: str,
                                   force: bool = False,
                                   stale_ok: bool = False) -> Optional[dict]:
    """Minute closes for one stock: {"pre_close": float|None,
    "points": [[ts, close], ...]}. DB-cached per (secid, date); today's
    rows refresh after TRENDS_TTL, past dates never refetch. Returns None
    when the secid yields no data (wrong prefix / upstream failure) and
    no cache exists. When the fetch yields nothing usable and there is no
    same-date cache row, falls back to the most recent cached payload for
    this secid under any date (weekend/early-morning: Saturday asks for
    Saturday, but Friday's session is the data the curve needs).
    v1.4.0: when Eastmoney yields nothing for today (throttled server
    IP), Tencent minute data is tried before the cache fallback; after a
    hard failure on all sources the secid backs off for
    TRENDS_FAIL_BACKOFF seconds (upstream skipped, cache fallback only).
    v1.4.4: Eastmoney hosts are tried in TRENDS_HOSTS order (push2his,
    then push2delay — Tencent US minute data has no usable series, so
    US curves need the alternate Eastmoney host as their fallback).
    v1.4.5: when both Eastmoney hosts fail (s-sj2 IP throttled on
    both), Yahoo Finance 1m chart data is tried before Tencent.
    2026-12-15: Eastmoney trends2 is unreachable from s-sj2 (push2his
    connect-fail, push2delay 502) and Yahoo A/HK minute data lags
    ~15min, so for A/HK today Tencent ifzq minute data (realtime,
    verified 2026-12-15: HK last point 11:33 at 11:32 Beijing,
    pre_close in qt[4]; Sina getKLineData scale=1 is realtime for
    A-shares but returns null for HK) is the primary, Eastmoney the
    backup, Yahoo last. US/JP/KR/TW keep Eastmoney -> Yahoo ->
    Tencent (Tencent US minute data is a single placeholder row).

    force=True (rotation slice) bypasses the fresh-cache return so the
    secid actually refetches on its rotation turn; the per-secid
    failure backoff below still applies, so a throttled upstream is
    never hammered by the rotation.

    stale_ok=True (series compute): a same-date DB row is served
    however old it is, with no upstream fetch -- the rotation owns
    refreshing, and a cold _series_cache after restart must rebuild
    the full-day base curve from DB in seconds instead of refetching
    every holding through the per-source budget (2026-12-18: curves
    showed only the own-points afternoon tail for minutes). Only a
    missing row still fetches upstream -- or a poison row (pre-open
    template, see _usable_trends_payload), which is deleted and
    refreshed instead of served, bounded by the failure backoff."""
    today_str = datetime.now(CN_TZ).strftime("%Y-%m-%d")
    with db() as conn:
        row = conn.execute(
            "SELECT payload, fetched_at FROM stock_trends_cache WHERE secid=? AND date=?",
            (secid, date_str)).fetchone()
    # Read-side sanity (see _usable_trends_payload): a pre-open
    # template row is deleted, never served as today's base curve,
    # and the fetch below refreshes it -- stale_ok included, since
    # the row is fake however old it is. The per-secid failure
    # backoff still bounds that refresh to once per backoff window.
    cleaned_row = _usable_trends_payload(
        secid, date_str, json.loads(row["payload"]),
        fetched_at=row["fetched_at"]) if row else None
    if row and cleaned_row is None:
        with db() as conn:
            conn.execute(
                "DELETE FROM stock_trends_cache WHERE secid=? AND date=?",
                (secid, date_str))
        row = None
    if cleaned_row and not force and (stale_ok or date_str < today_str
                              or time.time() - row["fetched_at"] < _trends_ttl()):
        return cleaned_row

    def _fallback():
        if cleaned_row:
            return cleaned_row
        with db() as conn:
            latest = conn.execute(
                "SELECT payload, fetched_at, date FROM stock_trends_cache "
                "WHERE secid=? ORDER BY date DESC LIMIT 1",
                (secid,)).fetchone()
        if not latest:
            return None
        return _usable_trends_payload(
            secid, latest["date"], json.loads(latest["payload"]),
            fetched_at=latest["fetched_at"])

    # Per-secid failure backoff (v1.4.0): after all upstreams fail, skip
    # upstream calls for TRENDS_FAIL_BACKOFF so the warm loop doesn't
    # hammer a throttled IP. Fresh same-date cache already returned above.
    if time.time() < _trends_fail_until.get(secid, 0):
        return _fallback()

    payload = None
    short_payload = False   # Tencent definitively has no minute data
    tencent_tried = False
    if date_str == today_str and secid.split(".", 1)[0] in ("0", "1", "116"):
        tencent_tried = True
        try:
            payload = await _fetch_tencent_trends(secid, date_str)
        except _ShortTrendsPayload:
            short_payload, payload = True, None
        except Exception:
            payload = None
        # Write-side sanity: a pre-open/full-day template payload is
        # discarded here so the fallbacks get their chance and the
        # poison row is never cached in the first place.
        payload = _usable_trends_payload(
            secid, date_str, payload, fetched_at=time.time())
    for host in TRENDS_HOSTS if payload is None else ():
        if _upstream_manager.is_silenced_url(
                f"https://{host}.eastmoney.com/"):
            continue  # push2 系静默中：不试、不重试，直接走 Yahoo/腾讯兜底
        try:
            resp = await upstream_get(
                f"https://{host}.eastmoney.com/api/qt/stock/trends2/get"
                f"?secid={secid}&fields1=f1,f2,f3,f4,f5,f6,f7,f8,f9,f10,f11,f12,f13"
                "&fields2=f51,f52,f53,f54,f55,f56,f57,f58&iscr=0&iscca=0",
                referer=TRENDS_REF, timeout=8)
            data = resp.json().get("data")
            if not data:
                continue    # throttled/empty on this host: try the next
            points = []
            for line in data.get("trends") or []:
                parts = line.split(",")
                try:
                    ts = int(datetime.strptime(parts[0], "%Y-%m-%d %H:%M")
                             .replace(tzinfo=CN_TZ).timestamp())
                    points.append([ts, float(parts[2])])
                except (ValueError, IndexError):
                    continue
            if points:
                payload = _usable_trends_payload(
                    secid, date_str,
                    {"pre_close": _fnum(data.get("preClose")),
                     "points": points}, fetched_at=time.time())
                if payload:
                    if host != TRENDS_HOSTS[0]:
                        print(f"[trends] {secid} via {host}", flush=True)
                    break
                # Template-only payload from this host: try the next.
        except Exception:
            continue

    if payload is None and date_str == today_str:
        # Primary/backup yielded nothing usable: Yahoo next (delayed
        # ~15min for A/HK, but better than a stale cache), then
        # Tencent if it was not already the primary.
        try:
            payload = await _fetch_yahoo_trends(secid, date_str)
        except Exception:
            payload = None
        payload = _usable_trends_payload(
            secid, date_str, payload, fetched_at=time.time())
        if payload is None and not tencent_tried:
            try:
                payload = await _fetch_tencent_trends(secid, date_str)
            except _ShortTrendsPayload:
                short_payload, payload = True, None
            except Exception:
                payload = None
            payload = _usable_trends_payload(
                secid, date_str, payload, fetched_at=time.time())

    if payload and payload.get("points"):
        if not payload.get("pre_close") and \
                secid.split(".", 1)[0] in ("0", "1", "116", "105", "106", "107"):
            # Fall back to the Sina quote cache's prev close (A/HK/US only).
            sym = to_sina_symbol(secid.split(".", 1)[1])
            q = _quote_cache["quotes"].get(sym) if sym else None
            if q:
                payload["pre_close"] = q.get("prev_close") or (
                    q["current"] / (1 + q["change_pct"] / 100) if q.get("current") else None)
        _trends_fail_until.pop(secid, None)
        with db() as conn:
            conn.execute(
                "INSERT INTO stock_trends_cache(secid, date, payload, fetched_at) VALUES(?,?,?,?) "
                "ON CONFLICT(secid, date) DO UPDATE SET payload=excluded.payload, fetched_at=excluded.fetched_at",
                (secid, date_str, json.dumps(payload), time.time()))
        return payload

    # Every total failure backs off: short payload (definitive
    # no-minute-data) for 24h, anything else for TRENDS_FAIL_BACKOFF.
    # The old hard-fail-only gate left a hole -- Eastmoney answering
    # empty with Tencent/Yahoo also empty set no backoff at all, so
    # stale_ok series computes refetched the secid on every pass.
    _trends_fail_until[secid] = time.time() + (
        TRENDS_NO_DATA_BACKOFF if short_payload else TRENDS_FAIL_BACKOFF)
    return _fallback()



async def fetch_stock_trends(secid: str, date_str: str,
                             force: bool = False,
                             stale_ok: bool = False) -> Optional[dict]:
    """Singleflight wrapper: concurrent page + rotation requests for
    the same (secid, date) share one upstream fetch instead of doubling
    Tencent load (2026-12-15 throttling fix). force is not part of the
    key: a page read joining an in-flight rotation fetch (or vice
    versa) gets the same upstream result either way."""
    return await _singleflight(
        f"trends:{secid}:{date_str}",
        lambda: _fetch_stock_trends_once(secid, date_str, force=force,
                                         stale_ok=stale_ok))

async def fetch_holding_trends(code: str, market_map: Optional[dict], date_str: str,
                               name: Optional[str] = None,
                               market: Optional[str] = None,
                               force: bool = False,
                               stale_ok: bool = False) -> Optional[dict]:
    """Trends for one holding, trying secid candidates in order; remembers
    the working prefix per ticker and backs off TRENDS_TTL after a total
    failure so a bad code doesn't hammer upstream on every page refresh.
    JP/KR/TW holdings (ISIN / bare local codes) resolve via the suggest
    API instead (see resolve_em_secid); holdings with a known market
    (overseas archive) build the secid directly from code + market."""
    c = (code or "").strip().upper()
    if not _holding_has_minute_data(c, market_map, market):
        # Bond/convertible/other no-minute-data code class: never
        # spend an upstream request on it from any path (rotation,
        # warm, prewarm, series). Bond funds ride their proxy ETF,
        # feeder funds their tracking index -- neither goes through
        # here as a holding.
        return None
    if not force and not stale_ok and time.time() - _secid_fail_at.get(c, 0) < _trends_ttl():
        return None
    async with _trends_sem:
        secid = _direct_em_secid(c, market)
        if secid:
            tr = await fetch_stock_trends(secid, date_str, force=force,
                                          stale_ok=stale_ok)
            if tr and tr.get("points"):
                return tr
            # Known market + exact code: never fall back to a name-prefix
            # suggest lookup (it can substitute a different listing,
            # e.g. Samsung preferred).
            _secid_fail_at[c] = time.time()
            return None
        if _em_want_types(c, market_map):
            secid = await resolve_em_secid(c, name, market_map)
            if secid:
                tr = await fetch_stock_trends(secid, date_str, force=force,
                                          stale_ok=stale_ok)
                if tr and tr.get("points"):
                    return tr
        else:
            for secid in _secid_candidates(c, market_map):
                tr = await fetch_stock_trends(secid, date_str, force=force,
                                          stale_ok=stale_ok)
                if tr and tr.get("points"):
                    _us_prefix_cache[c] = secid.split(".", 1)[0]
                    return tr
    _secid_fail_at[c] = time.time()
    return None


def _fund_curve(holdings: list, trends_by_code: dict, start_ts: int,
                residual_pct: float = 0.0) -> list:
    """Fund intraday estimate curve from holdings' minute trends:
    pct(t) = sum(weight% * stock change%(t)) / 100 on the union minute
    grid (Asia/Shanghai day from start_ts), forward-filled per stock
    (excluded before its first point), no renormalization — same
    convention as /api/estimates. With residual_pct > 0 (P0 fill), the
    undisclosed stock weight additionally moves at the disclosed
    holdings' weighted-average change at each timestamp, mirroring
    _live_est_pct. Downsampled to 5-minute buckets."""
    per_stock = []  # (weight, [(ts, chg_pct), ...])
    for h in holdings:
        if not h["weight"]:
            continue  # zero-weight rows (e.g. feeder-fund artifacts) carry no signal
        tr = trends_by_code.get(h["code"])
        if not tr or not tr.get("pre_close"):
            continue
        pre = tr["pre_close"]
        pts = [(ts, (close - pre) / pre * 100) for ts, close in tr["points"] if ts >= start_ts]
        if pts:
            per_stock.append((h["weight"], pts))
    if not per_stock:
        return []
    grid = sorted({ts for _, pts in per_stock for ts, _ in pts})
    idx = [0] * len(per_stock)
    last = [None] * len(per_stock)
    buckets = {}
    for ts in grid:
        total, any_data = 0.0, False
        wchg, quoted_w = 0.0, 0.0
        for i, (w, pts) in enumerate(per_stock):
            while idx[i] < len(pts) and pts[idx[i]][0] <= ts:
                last[i] = pts[idx[i]][1]
                idx[i] += 1
            if last[i] is not None:
                total += w * last[i] / 100
                wchg += w * last[i]
                quoted_w += w
                any_data = True
        if any_data and residual_pct > 0 and quoted_w > 0:
            total += residual_pct * (wchg / quoted_w) / 100
        if any_data:
            # Bucket timestamp = bucket start (5-min grid); the value is the
            # last computed point inside the bucket. Beijing session opens
            # (09:30 etc.) fall on the grid, so the first bucket is the open.
            buckets[(ts // 300) * 300] = round(total, 2)
    return [[ts, pct] for ts, pct in sorted(buckets.items())]


# ETF feeder funds （联接） disclose no stock holdings; their curve (and,
# as a bonus, estimate) comes from the tracking index instead (v1.2.0).
SUGGEST_TOKEN = "D43BF722C8E33BDC906FB84D85E326E8"  # Eastmoney public web suggest token


def _is_feeder(fund_name: Optional[str], holdings: list) -> bool:
    return "ETF联接" in (fund_name or "") or not holdings


async def _fetch_benchmark_index_name(fund_code: str) -> Optional[str]:
    """Tracking index name from the fund's F10 基金概况 page （跟踪标的 /
    业绩比较基准）, e.g. 中证畜牧养殖指数 (verified 2026-11-20)."""
    try:
        resp = await upstream_get(
            f"https://fundf10.eastmoney.com/jbgk_{fund_code}.html",
            referer="https://fundf10.eastmoney.com/", timeout=15)
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", resp.text))
        m = re.search(r"跟踪标的\s*([^\s]+)", text)
        if m and "指数" in m.group(1):
            return m.group(1).strip()
        m = re.search(r"业绩比较基准\s*(.+?指数)", text)
        if m:
            return m.group(1).strip()
    except Exception:
        pass
    return None


async def _suggest_index_secid(index_name: str) -> Optional[str]:
    """Resolve an index name to an Eastmoney secid via the suggest API.
    Tries the full name, then progressively shorter prefixes (the suggest
    index lists short names, e.g. 中证畜牧 for 中证畜牧养殖指数）."""
    from urllib.parse import quote
    core = index_name[:-2] if index_name.endswith("指数") else index_name
    queries = []
    for q in [index_name, core]:
        if q and q not in queries:
            queries.append(q)
    c = core
    while len(c) > 4:
        c = c[:-1]
        if c not in queries:
            queries.append(c)
    for q in queries:
        try:
            resp = await upstream_get(
                "https://searchapi.eastmoney.com/api/suggest/get?input=" + quote(q) +
                f"&type=14&token={SUGGEST_TOKEN}",
                referer="https://quote.eastmoney.com/", timeout=10)
            rows = (resp.json().get("QuotationCodeTable") or {}).get("Data") or []
            for r in rows:
                qid = str(r.get("QuoteID") or "")
                name = str(r.get("Name") or "")
                if re.fullmatch(r"[012]\.\d{6}", qid) and len(name) >= 4 and \
                        (index_name.startswith(name) or name in index_name or core.startswith(name)):
                    return qid
        except Exception:
            continue
    return None


async def resolve_fund_index(fund_code: str) -> Optional[dict]:
    """{"index_name", "secid"} for a feeder fund, DB-cached in
    fund_index_map. Failures are cached too and retried after a day."""
    with db() as conn:
        row = conn.execute(
            "SELECT index_name, secid, fetched_at FROM fund_index_map WHERE fund_code=?",
            (fund_code,)).fetchone()
    if row and row["secid"]:
        return {"index_name": row["index_name"], "secid": row["secid"]}
    if row and row["index_name"] and time.time() - row["fetched_at"] < 86400:
        # Name known, secid not resolved yet (suggest throttled/unknown):
        # surface the name, retry the secid after a day.
        return {"index_name": row["index_name"], "secid": None}
    if row and time.time() - row["fetched_at"] < 86400:
        return None
    index_name = await _fetch_benchmark_index_name(fund_code)
    secid = await _suggest_index_secid(index_name) if index_name else None
    with db() as conn:
        conn.execute(
            "INSERT INTO fund_index_map(fund_code, index_name, secid, fetched_at) VALUES(?,?,?,?) "
            "ON CONFLICT(fund_code) DO UPDATE SET index_name=excluded.index_name, "
            "secid=excluded.secid, fetched_at=excluded.fetched_at",
            (fund_code, index_name, secid, time.time()))
    _memo_invalidate("fund_index", fund_code)
    if secid:
        return {"index_name": index_name, "secid": secid}
    return {"index_name": index_name, "secid": None} if index_name else None


def _residual_pct(coverage: float, stock_position: Optional[float]) -> float:
    """Undisclosed stock weight (% of NAV): total stock position minus the
    disclosed top-10 coverage, floored at 0. Unknown position -> 0 (old
    no-fill behavior)."""
    if stock_position is None:
        return 0.0
    return max(stock_position - coverage, 0.0)


# TrueNAV 1.3 half-blend (2026-12-16 backtest, 148 funds / 26343
# fund-days): the undisclosed residual moves half at the disclosed
# holdings' weighted-average change and half at the fund's top-3
# fine-theme bk indexes (weight-normalized). Pure theme substitution
# was not significant and hurt high-credibility/index/QDII subsets;
# blend50 improved every type/credibility tier (fund-equal MAE
# 0.6425 -> 0.6134). Enabled only when the mapped top-3 theme weight
# is >= 5% of NAV and a bk change is available for today; otherwise
# the 1.2 disclosed-average fill applies unchanged.
_THEME_BLEND_MIN_WEIGHT = 5.0


def _theme_norm_change(weights: list, changes: dict):
    """Weight-normalized theme-index change (%) for [(theme_id, w%)],
    or None when the blend must not apply: mapped weight < 5% of NAV,
    or no theme has a change (bk fetch failed / index not yet
    published that day / A-share closed). Themes without a change are
    dropped and the rest renormalized, matching the backtest."""
    if sum(w for _, w in weights or []) < _THEME_BLEND_MIN_WEIGHT:
        return None
    num, den = 0.0, 0.0
    for tid, w in weights:
        chg = (changes or {}).get(tid)
        if chg is not None and w:
            num += w * chg
            den += w
    return num / den if den > 0 else None


async def _theme_blend_changes(weights_by_code: dict) -> dict:
    """{fund_code: theme norm change % | None} for the live estimate.

    weights_by_code: {fund_code: [(theme_id, weight%)] top-3, computed
    from the current holdings + _stock_main_themes (not the fund_theme
    table, whose refresh can lag a holdings update; backtest top-3 vs
    all-theme differed by 0.0006 MAE). bk changes reuse the
    _fetch_bk_index cache, fetched once per distinct bk across funds.
    A payload that is not today's (A-share closed / pre-open) or a
    failed fetch yields None for that theme -> blend falls back."""
    need = sorted({_SECTOR_THEME_BY_ID[tid][2]
                   for weights in weights_by_code.values()
                   if sum(w for _, w in weights) >= _THEME_BLEND_MIN_WEIGHT
                   for tid, _ in weights if tid in _SECTOR_THEME_BY_ID})
    bk_by_code = {}
    if need:
        got = await asyncio.gather(
            *[_fetch_bk_index(bk) for bk in need], return_exceptions=True)
        bk_by_code = {bk: (v if isinstance(v, dict) else None)
                      for bk, v in zip(need, got)}
    out = {}
    for code, weights in weights_by_code.items():
        changes = {}
        for tid, _ in weights:
            theme = _SECTOR_THEME_BY_ID.get(tid)
            payload = bk_by_code.get(theme[2]) if theme else None
            if payload and payload.get("is_today"):
                changes[tid] = payload.get("change_pct")
        out[code] = _theme_norm_change(weights, changes)
    return out


def _live_est_pct(holdings: list, syms: list, quotes: dict,
                  stock_position: Optional[float] = None,
                  theme_change: Optional[float] = None):
    """Main estimate from live quotes: sum(weight% * change%) / 100 over
    quoted holdings (no renormalization), plus residual fill: the
    undisclosed stock weight (total stock position - top-10 coverage)
    moves at the disclosed holdings' weighted-average change instead of
    being assumed flat (TrueNAV 1.1/1.2). TrueNAV 1.3: when
    theme_change (top-3 theme bk norm change, see _theme_blend_changes)
    is available, the residual moves half at the disclosed average and
    half at the theme change. Single source for /api/estimates, the
    final point of /api/history/today and the detail estimate, so the
    curve end and the card number are the same computation."""
    est_pct, coverage, quoted_w, wchg = 0.0, 0.0, 0.0, 0.0
    for h, sym in zip(holdings, syms):
        coverage += h["weight"]
        q = quotes.get(sym) if sym else None
        if q:
            est_pct += h["weight"] * q["change_pct"] / 100
            quoted_w += h["weight"]
            wchg += h["weight"] * q["change_pct"]
    residual = _residual_pct(coverage, stock_position)
    if residual > 0 and quoted_w > 0:
        disclosed_avg = wchg / quoted_w
        if theme_change is not None:
            disclosed_avg = 0.5 * disclosed_avg + 0.5 * theme_change
        est_pct += residual * disclosed_avg / 100
    return est_pct, coverage


def _quoted_weight(holdings: list, syms: list, quotes: dict) -> float:
    """Weight of holdings with a live quote that actually moved.

    "Quoted" means more than "a quote row exists": Sina returns no line
    for bank-market/exchange bonds (7-digit codes have no Sina symbol at
    all; 6-digit bond codes come back with current 0.000, which the
    parsers rewrite to prev close, i.e. a forced 0.00%). Such a quote
    carries no live price information, so it must not count as quotable
    -- otherwise a bond fund like 004103 (top-10 all bonds, ~81.6%)
    never reaches the bond proxy below. A genuinely flat stock also
    reads 0.00%, but the proxy only fires for bond-type funds, where
    the 511260 proxy is the better estimate anyway.
    """
    w = 0.0
    for h, sym in zip(holdings, syms):
        q = quotes.get(sym) if sym else None
        if q and q.get("change_pct") not in (None, 0.0):
            w += h["weight"]
    return w


# Bond-ETF proxy upgrade (2026-12-18 backtest, ~/truenav-backtest/
# report-bond.md): proxy selection by fund name + performance-benchmark
# component weights + explicit tenor (combined_proxy), plus a per-fund
# alpha/beta duration scaling fitted on the selected proxy (see
# _compute_bond_beta). The old FTYPE-substring table stays as the
# no-information fallback: convertible/credit/chengtou fund FTYPEs are
# mostly 债券型-混合二级/长债, so the subtype trigger alone never
# reached those proxies. Branch: bond-type or 指数型-固收 funds with
# no quotable holding (quoted_w == 0); money funds never enter.
# code -> (trends secid, Sina symbol, display name); 159xxx are SZ
# (sz/0.), the rest SH (sh/1.).
BOND_PROXY_CATALOG = {
    "511260": ("1.511260", "sh511260", "十年国债ETF国泰"),
    "511010": ("1.511010", "sh511010", "5年国债ETF国泰"),
    "511090": ("1.511090", "sh511090", "30年国债ETF鹏扬"),
    "511520": ("1.511520", "sh511520", "政金债ETF富国"),
    "159649": ("0.159649", "sz159649", "国开债ETF华安"),
    "159650": ("0.159650", "sz159650", "国开债ETF博时"),
    "511360": ("1.511360", "sh511360", "短融ETF海富通"),
    "511200": ("1.511200", "sh511200", "信用债ETF华夏"),
    "511030": ("1.511030", "sh511030", "公司债ETF平安"),
    "511220": ("1.511220", "sh511220", "城投债ETF海富通"),
    "511380": ("1.511380", "sh511380", "可转债ETF博时"),
    "511060": ("1.511060", "sh511060", "5年地方债ETF海富通"),
    "511270": ("1.511270", "sh511270", "10年地方债ETF海富通"),
    "159816": ("0.159816", "sz159816", "0-4年地方债ETF鹏华"),
}
# Legacy subtype table (fallback selection only), first match wins.
BOND_PROXIES = {
    "可转债": BOND_PROXY_CATALOG["511380"],
    "中短债": BOND_PROXY_CATALOG["511360"],
    "短债": BOND_PROXY_CATALOG["511360"],
    "信用": BOND_PROXY_CATALOG["511200"],
    "城投": BOND_PROXY_CATALOG["511220"],
    "地方债": BOND_PROXY_CATALOG["511060"],
}
BOND_PROXY_DEFAULT = BOND_PROXY_CATALOG["511260"]
BOND_PROXY_SYMBOLS = sorted(p[1] for p in BOND_PROXY_CATALOG.values())
BOND_PROXY_SECIDS = sorted(p[0] for p in BOND_PROXY_CATALOG.values())
# Credit proxy quote missing (511200 listed 2025-01, thin book) ->
# fall back to the older company-bond ETF, same chain as the backtest.
_BOND_PROXY_FALLBACK = {"511200": "511030"}
FUND_BENCHMARK_TTL = 30 * 86400   # benchmark/name rarely change
_BENCHMARK_FAIL_BACKOFF = 3600    # F10 retry delay after a failed fetch
_benchmark_tasks: dict = {}       # fund_code -> refresh Task
_benchmark_fail_at: dict = {}     # fund_code -> last failure ts
_BOND_BETA_MIN_N = 40             # pairs needed to calibrate (backtest)
_BOND_CREDIT_PAT = r"信用债|公司债|企业债|产业债|中高等级|高收益债|科创债|民企债|信用类"


def _is_bond_proxy_ftype(fund_type: Optional[str]) -> bool:
    """Bond-proxy branch eligibility by FTYPE: bond funds and
    指数型-固收 (which carries no 债券 substring and used to fall
    through to a ~0 holdings estimate). Money funds are neither."""
    t = fund_type or ""
    return "债券" in t or "指数型-固收" in t


def _prod_bond_proxy_code(fund_type: str) -> str:
    """Legacy FTYPE-substring selection (no name/benchmark info)."""
    t = fund_type or ""
    for key, code in (("可转债", "511380"), ("中短债", "511360"),
                      ("短债", "511360"), ("信用", "511200"),
                      ("城投", "511220"), ("地方债", "511060")):
        if key in t:
            return code
    return "511260"


def _bench_components(benchmark: Optional[str]) -> list:
    """[(component_text, weight_pct_or_None)] split on + (backtest)."""
    if not benchmark:
        return []
    out = []
    for part in re.split(r"[+＋]", benchmark):
        m = re.search(r"[*×xX]\s*(\d+(?:\.\d+)?)\s*%", part)
        out.append((part.strip(), float(m.group(1)) if m else None))
    return out


def _bench_weight(benchmark: Optional[str], pattern: str) -> float:
    """Total benchmark weight (%) of components matching pattern.
    A single-component benchmark without an explicit weight is 100;
    a weightless component of a multi-component benchmark counts 0,
    so a minor sleeve never drives selection."""
    comps = _bench_components(benchmark)
    if not comps:
        return 0.0
    total = 0.0
    for text, w in comps:
        if re.search(pattern, text):
            total += w if w is not None else (100.0 if len(comps) == 1
                                              else 0.0)
    return total


def _tenor_of_text(text: Optional[str]) -> Optional[float]:
    """Explicit tenor (years, range midpoint) in a name/benchmark
    component, or None (backtest tenor_of_text)."""
    if not text:
        return None
    if re.search(r"30\s*年|超长", text):
        return 30.0
    m = re.search(r"(\d+(?:\.\d+)?)\s*[-~—]\s*(\d+(?:\.\d+)?)\s*年", text)
    if m:
        return (float(m.group(1)) + float(m.group(2))) / 2
    m = re.search(r"(\d+(?:\.\d+)?)\s*年期?(?:国债|政金|国开|地方|政策性|农发)",
                  text)
    if m:
        return float(m.group(1))
    if re.search(r"短债|中短|超短|短融|同业存单", text):
        return 1.0
    if "长债" in text:
        return 8.0
    return None


def _bond_tenor(fund_name: str, benchmark: Optional[str]) -> Optional[float]:
    """Explicit tenor: fund name first, else the highest-weight
    benchmark component's tenor (a minor component's tenor must not
    drive selection). Weightless multi-components all count 0, so
    the first tenor-bearing one wins; a single weightless component
    is the whole benchmark."""
    t = _tenor_of_text(fund_name)
    if t is not None:
        return t
    comps = _bench_components(benchmark)
    if not comps:
        return None
    weights = [(w if w is not None else (100.0 if len(comps) == 1 else 0.0))
               for _text, w in comps]
    top = max(weights)
    for (text, _w), w in zip(comps, weights):
        if w == top:
            t = _tenor_of_text(text)
            if t is not None:
                return t
    return None


def _is_short_bond(fund_name: str, benchmark: Optional[str],
                   fund_type: str) -> bool:
    t = _bond_tenor(fund_name, benchmark)
    return ((fund_type or "") == "债券型-中短债"
            or bool(re.search(r"短债|中短|超短|短融|同业存单",
                              fund_name or ""))
            or (t is not None and t <= 2.5))


def _is_rates_bond(fund_name: str, benchmark: Optional[str]) -> bool:
    text = (fund_name or "") + " " + (benchmark or "")
    return bool(re.search(
        r"国债|政金|政策性金融|国开|农发|口行|地方政府债|地方债|利率债|同业存单",
        text))


# Disclosed-holdings selection signal (2026-12-22): name/benchmark
# carry no tenor for funds like 004103 (78% ultra-long special
# treasury bonds, benchmark 中证综合债), so they fell into the 10y
# bucket and missed a +0.25% day at +0.05%. Strong disclosed
# weights are the actual portfolio and win over name/benchmark
# inference; thresholds mirror the benchmark-weight rules.
_BOND_HOLDING_PATTERNS = (
    ("convertible", r"转债|可转换"),
    ("ultralong", r"超长|30\s*年|50\s*年|30国债|50国债"),
    ("chengtou", r"城投"),
    ("localgov", r"地方政府债|地方债"),
    ("credit", _BOND_CREDIT_PAT + r"|中期票据|短期融资券|超短期融资券"),
    ("short", r"短融|超短融|同业存单|短期融资"),
)


def _bond_holding_weights(holdings) -> dict:
    """{category: disclosed weight %} from holding names, plus a
    weight-averaged explicit tenor over tenor-bearing holdings."""
    out = {k: 0.0 for k, _p in _BOND_HOLDING_PATTERNS}
    tenor_w = tenor_sum = 0.0
    for h in holdings or []:
        if not isinstance(h, dict):
            continue
        try:
            w = float(h.get("weight") or 0)
        except (TypeError, ValueError):
            continue
        if w <= 0:
            continue
        name = h.get("name") or ""
        for key, pat in _BOND_HOLDING_PATTERNS:
            if re.search(pat, name):
                out[key] += w
        t = _tenor_of_text(name)
        if t is not None:
            tenor_w += w
            tenor_sum += w * t
    out["tenor_w"] = tenor_w
    out["tenor_avg"] = tenor_sum / tenor_w if tenor_w else None
    return out


def _bond_holding_proxy(holdings, fund_name: str = "",
                        benchmark: Optional[str] = None,
                        fund_type: str = "") -> Optional[str]:
    """Proxy code from strong disclosed-holding weights, or None to
    fall through to name/benchmark selection."""
    if not holdings:
        return None
    w = _bond_holding_weights(holdings)
    if w["convertible"] >= 40:
        return "511380"
    if w["ultralong"] >= 30:
        return "511090"
    if w["chengtou"] >= 50:
        return "511220"
    if w["localgov"] >= 50:
        t = _bond_tenor(fund_name, benchmark)
        if t is not None and t >= 8:
            return "511270"
        if t is not None and t <= 2.5:
            return "159816"
        return "511060"
    if w["credit"] >= 50:
        if w["short"] >= 30 or _is_short_bond(fund_name, benchmark,
                                                fund_type):
            return "511360"
        return "511200"
    if w["short"] >= 50:
        return "511360"
    if w["tenor_w"] >= 50 and w["tenor_avg"] is not None:
        t = w["tenor_avg"]
        if t >= 15:
            return "511090"
        if t >= 6.5:
            return "511260"
        if t >= 4:
            return "511010"
        if t >= 2.5:
            return "159649"
        return "511360"
    return None


def _bond_proxy_code_for(fund_name: str = "",
                         benchmark: Optional[str] = None,
                         fund_type: str = "",
                         holdings=None) -> str:
    """Combined proxy selection: strong disclosed-holding weights
    first (2026-12-22, see _bond_holding_proxy), then the backtest
    combined_proxy rules -- convertible / chengtou / local-gov /
    credit by name or dominant benchmark weight, explicit-tenor
    rates buckets, else the legacy FTYPE rule. Short explicit tenor
    keeps 短融 (swapping short funds to 0-3y 国开 made backtest MAE
    worse); only an 指数型-固收 fund with an explicit rates tenor
    uses 159650."""
    name = fund_name or ""
    bench = benchmark or ""
    text = name + " " + bench
    held = _bond_holding_proxy(holdings, name, bench, fund_type)
    if held:
        return held
    if re.search(r"转债|可转换", name) or \
            _bench_weight(bench, r"转债|可转换") >= 40:
        return "511380"
    if "城投" in name or _bench_weight(bench, r"城投") >= 50:
        return "511220"
    if re.search(r"地方政府债|地方债", name) or \
            _bench_weight(bench, r"地方政府债|地方债") >= 50:
        t = _bond_tenor(name, bench)
        if t is not None and t >= 8:
            return "511270"
        if t is not None and t <= 2.5:
            return "159816"
        return "511060"
    if re.search(_BOND_CREDIT_PAT, name) or \
            _bench_weight(bench, _BOND_CREDIT_PAT) >= 50:
        return "511360" if _is_short_bond(name, bench, fund_type) \
            else "511200"
    t = _bond_tenor(name, bench)
    if t is not None:
        if t >= 15:
            return "511090"
        if t >= 6.5:
            return "511520" if re.search(r"政金|政策性|国开", text) \
                else "511260"
        if t >= 4:
            return "511010"
        if t >= 2.5:
            return "159649"
        if "指数型-固收" in (fund_type or "") and \
                _is_rates_bond(name, bench):
            return "159650"
        return "511360"
    if _is_short_bond(name, bench, fund_type):
        return "511360"
    return _prod_bond_proxy_code(fund_type)


def _bond_proxy_for(fund_type: str, fund_name: str = "",
                    benchmark: Optional[str] = None, holdings=None):
    """(trends secid, Sina symbol, display name) of the selected proxy."""
    return BOND_PROXY_CATALOG[
        _bond_proxy_code_for(fund_name, benchmark, fund_type, holdings)]


def _clamp_bond_proxy_change(proxy_code: str, change_pct: float) -> float:
    """Clamp the raw proxy move before alpha/beta: +/-1.0pp, or
    +/-6pp for the convertible proxy. The backtest fitted on qfq
    (dividend-adjusted) closes; live Sina quotes are unadjusted, so
    an ETF ex-dividend day or a premium/discount spike would
    otherwise pass straight into the estimate as a fake jump."""
    limit = 6.0 if proxy_code == "511380" else 1.0
    return min(limit, max(-limit, change_pct))


def _a_share_session_progress(moment=None) -> float:
    """Fraction of today's A-share session elapsed (09:30-11:30 /
    13:00-15:00; lunch break holds at 0.5, after close 1, before
    open 0). `moment` is a CN datetime or epoch seconds; default now.
    Alpha (a full-day carry-like term) is scaled by this intraday."""
    if moment is None:
        moment = datetime.now(CN_TZ)
    elif isinstance(moment, (int, float)):
        moment = datetime.fromtimestamp(moment, CN_TZ)
    mins = moment.hour * 60 + moment.minute + moment.second / 60
    if mins <= 570:
        return 0.0
    if mins < 690:
        return (mins - 570) / 240
    if mins < 780:
        return 0.5
    if mins < 900:
        return 0.5 + (mins - 780) / 240
    return 1.0


def _ols_bond_beta(pairs: list):
    """OLS actual = alpha + beta*proxy for bond funds: beta clamped
    to [0, 3], alpha (recomputed with the clamped beta) to +/-0.05pp.
    The stock-beta clamps ([0.5, 1.5] / +/-0.5) are far too wide at
    bond-fund MAE scale (backtest beta medians 0.2-0.7)."""
    n = len(pairs)
    mx = sum(p[0] for p in pairs) / n
    my = sum(p[1] for p in pairs) / n
    sxx = sum((p[0] - mx) ** 2 for p in pairs)
    sxy = sum((p[0] - mx) * (p[1] - my) for p in pairs)
    beta = sxy / sxx if sxx > 0 else 1.0
    beta = min(3.0, max(0.0, beta))
    alpha = min(0.05, max(-0.05, my - beta * mx))
    return alpha, beta


def _bond_beta_row(code: str) -> Optional[dict]:
    # Not memoized: beta freshness checks must see a just-stored row.
    try:
        with db() as conn:
            row = conn.execute(
                "SELECT * FROM fund_bond_beta WHERE fund_code=?",
                (code,)).fetchone()
    except Exception:
        return None
    return dict(row) if row else None


def _bond_beta_matches(row: Optional[dict], proxy_code: str) -> bool:
    """True when a stored bond alpha/beta was fitted on this proxy
    (511200/511030 count as one chain). A selection change (benchmark
    arriving, name learned) must not apply the old proxy's beta."""
    if not row or row.get("alpha") is None or row.get("beta") is None:
        return False
    fitted = row.get("proxy_code")
    if not fitted or fitted == proxy_code:
        return True
    return {fitted, proxy_code} == {"511200", "511030"}


def _apply_bond_beta(clamped_change: float, row: Optional[dict],
                     progress: float = 1.0) -> float:
    """alpha*progress + beta*clamped proxy change; unscaled when no
    usable row (new fund <40 pairs, or proxy mismatch handled by the
    caller passing row=None)."""
    if row and row.get("alpha") is not None and row.get("beta") is not None:
        return row["alpha"] * progress + row["beta"] * clamped_change
    return clamped_change


def _bond_credibility(row: Optional[dict]) -> Optional[str]:
    """Bond credibility tier from stored MAE (calibrated preferred):
    <=0.05 高, <=0.15 中, else 低 -- an order of magnitude tighter
    than the stock tiers. None with no backtest data."""
    if not row:
        return None
    mae = row.get("mae_cal")
    if mae is None:
        mae = row.get("mae_raw")
    if mae is None:
        return None
    return "高" if mae <= 0.05 else ("中" if mae <= 0.15 else "低")


def _bond_proxy_estimate(quoted_w: float, fund_type: str, quotes: dict,
                         fund_name: str = "",
                         benchmark: Optional[str] = None,
                         beta_row: Optional[dict] = None,
                         now_cn: Optional[datetime] = None,
                         holdings=None):
    """(proxy tuple, estimate%, clamped raw proxy change%) for a
    bond-branch fund, or None (not eligible, a holding is quotable,
    or the proxy quote -- and its 511030 fallback -- is missing).
    Single live formula for card / detail / minute recorder / curve
    final point: clamp, then alpha (session-progress scaled) + beta."""
    if quoted_w != 0 or not _is_bond_proxy_ftype(fund_type):
        return None
    code = _bond_proxy_code_for(fund_name, benchmark, fund_type,
                                holdings)
    proxy = BOND_PROXY_CATALOG[code]
    q = (quotes or {}).get(proxy[1])
    if (not q or q.get("change_pct") is None) and \
            code in _BOND_PROXY_FALLBACK:
        code = _BOND_PROXY_FALLBACK[code]
        proxy = BOND_PROXY_CATALOG[code]
        q = (quotes or {}).get(proxy[1])
    if not q or q.get("change_pct") is None:
        return None
    raw = _clamp_bond_proxy_change(code, q["change_pct"])
    row = beta_row if _bond_beta_matches(beta_row, code) else None
    est = _apply_bond_beta(raw, row, _a_share_session_progress(now_cn))
    return proxy, est, raw


def _bond_proxy_change(quoted_w: float, fund_type: str, quotes: dict,
                       fund_name: str = "",
                       benchmark: Optional[str] = None,
                       beta_row: Optional[dict] = None,
                       now_cn: Optional[datetime] = None,
                       holdings=None):
    """Bond-branch estimate% or None (see _bond_proxy_estimate)."""
    got = _bond_proxy_estimate(quoted_w, fund_type, quotes, fund_name,
                               benchmark, beta_row, now_cn,
                               holdings=holdings)
    return got[1] if got else None


# ---- fund benchmark cache (F10 jbgk, 30d TTL, never blocks) ----
_JBGK_LABELS = ("基金全称", "基金简称", "基金代码", "基金类型", "发行日期",
                "成立日期/规模", "资产规模", "份额规模", "基金管理人",
                "基金托管人", "基金经理人", "基金经理", "管理费率",
                "托管费率", "销售服务费率", "最高认购费率", "最高申购费率",
                "最高赎回费率", "业绩比较基准", "跟踪标的", "投资目标",
                "投资理念", "投资范围", "投资策略", "分红政策",
                "收益分配原则", "风险收益特征", "◆")


def _parse_jbgk_benchmark(text: str) -> dict:
    """{benchmark, fund_name} from an F10 jbgk page: 业绩比较基准 and
    基金全称 (fallback 基金简称), each cut at the next known label."""
    txt = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text or ""))

    def seg(label):
        i = txt.find(label)
        if i < 0:
            return None
        s = txt[i + len(label):].strip(" :：")
        cuts = [s.find(l) for l in _JBGK_LABELS
                if l != label and s.find(l) > 0]
        if cuts:
            s = s[:min(cuts)]
        return s.strip()[:300] or None

    return {"benchmark": seg("业绩比较基准"),
            "fund_name": seg("基金全称") or seg("基金简称")}


def _fund_benchmark_cached(code: str) -> Optional[dict]:
    """fund_benchmark row dict or None (DB only, never upstream)."""
    hit = _memo_get("benchmark", code)
    if hit is not _MISS:
        return hit
    try:
        with db() as conn:
            row = conn.execute(
                "SELECT * FROM fund_benchmark WHERE fund_code=?",
                (code,)).fetchone()
    except Exception:
        return None
    return _memo_put("benchmark", code, dict(row) if row else None)


async def _refresh_fund_benchmark(code: str):
    """Fetch + cache the F10 benchmark/name. Failure (or an empty
    parse) keeps the old row and backs off; a partial parse never
    overwrites a known field with NULL."""
    try:
        resp = await upstream_get(
            f"https://fundf10.eastmoney.com/jbgk_{code}.html",
            referer="https://fundf10.eastmoney.com/", timeout=15)
        parsed = _parse_jbgk_benchmark(resp.text)
        if parsed["benchmark"] or parsed["fund_name"]:
            with db() as conn:
                conn.execute(
                    "INSERT INTO fund_benchmark"
                    "(fund_code, benchmark, fund_name, fetched_at) "
                    "VALUES(?,?,?,?) ON CONFLICT(fund_code) DO UPDATE SET "
                    "benchmark=COALESCE(excluded.benchmark, "
                    "fund_benchmark.benchmark), "
                    "fund_name=COALESCE(excluded.fund_name, "
                    "fund_benchmark.fund_name), "
                    "fetched_at=excluded.fetched_at",
                    (code, parsed["benchmark"], parsed["fund_name"],
                     time.time()))
            _benchmark_fail_at.pop(code, None)
            _memo_invalidate("benchmark", code)
        else:
            _benchmark_fail_at[code] = time.time()
    except Exception:
        _benchmark_fail_at[code] = time.time()
    finally:
        if _benchmark_tasks.get(code) is asyncio.current_task():
            _benchmark_tasks.pop(code, None)


def _ensure_fund_benchmark(code: str) -> Optional[dict]:
    """Cached benchmark row (possibly stale/None) right away; a
    missing/stale row schedules a background refresh. The estimate
    path never waits on F10 -- selection falls back to name/FTYPE
    until the row lands."""
    cached = _fund_benchmark_cached(code)
    fetched = cached.get("fetched_at") if cached else None
    if isinstance(fetched, (int, float)):
        age = time.time() - fetched
        if age < FUND_BENCHMARK_TTL and cached.get("benchmark"):
            return cached
        if age < 86400 and not cached.get("benchmark"):
            # Partial parse (name only): retry daily, not every
            # estimate refresh, and not locked out for the full TTL.
            return cached
    if time.time() - _benchmark_fail_at.get(code, 0) < \
            _BENCHMARK_FAIL_BACKOFF:
        return cached
    t = _benchmark_tasks.get(code)
    if t is not None and not t.done():
        return cached
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return cached
    _benchmark_tasks[code] = loop.create_task(
        _refresh_fund_benchmark(code))
    return cached


def _holdings_cached(code: str) -> list:
    """Disclosed holdings from holdings_cache only (any age, no
    upstream) -- the selection signal must never block an estimate."""
    hit = _memo_get("holdings", code)
    if hit is not _MISS:
        return hit
    try:
        with db() as conn:
            row = conn.execute(
                "SELECT holdings_json FROM holdings_cache "
                "WHERE fund_code=?", (code,)).fetchone()
        return _memo_put("holdings", code,
                         json.loads(row["holdings_json"]) if row else [])
    except Exception:
        return []


def _bond_context(code: str, fund_name: str = ""):
    """(name for selection, benchmark, disclosed holdings) for a
    bond-branch fund: the caller's fund name (watchlist/detail)
    wins, else the cached F10 full name; benchmark from cache,
    refresh scheduled in background; holdings from cache only."""
    cached = _ensure_fund_benchmark(code)
    name = fund_name if fund_name and fund_name != code else \
        ((cached or {}).get("fund_name") or fund_name or "")
    return name, (cached or {}).get("benchmark"), _holdings_cached(code)


def _ftype_cached(code: str) -> str:
    """FTYPE from fund_type_cache only (any age; '' when unknown)."""
    hit = _memo_get("ftype", code)
    if hit is not _MISS:
        return hit
    try:
        with db() as conn:
            row = conn.execute(
                "SELECT ftype FROM fund_type_cache WHERE fund_code=?",
                (code,)).fetchone()
    except Exception:
        return ""
    return _memo_put("ftype", code, (row["ftype"] if row else "") or "")


def _fund_name_cached(code: str) -> str:
    """A watchlist name for the fund (any user), '' when none.
    Not memoized: a just-added watchlist name must feed bond
    selection immediately."""
    try:
        with db() as conn:
            row = conn.execute(
                "SELECT fund_name FROM user_funds WHERE fund_code=? "
                "AND fund_name<>'' AND fund_name<>fund_code LIMIT 1",
                (code,)).fetchone()
    except Exception:
        return ""
    return row["fund_name"] if row else ""


def _bond_selection_cached(code: str, fund_name: str = "",
                           fund_type: Optional[str] = None) -> str:
    """Selected proxy code from DB caches only (no upstream, no
    refresh scheduling) -- for freshness/mismatch checks."""
    cached = _fund_benchmark_cached(code) or {}
    name = fund_name if fund_name and fund_name != code else \
        (cached.get("fund_name") or _fund_name_cached(code) or "")
    ftype = _ftype_cached(code) if fund_type is None else fund_type
    return _bond_proxy_code_for(name, cached.get("benchmark"), ftype,
                                _holdings_cached(code))


def _index_latest_chg(tr: Optional[dict]) -> Optional[float]:
    """Tracking index latest change% vs preClose (feeder-fund estimate)."""
    if tr and tr.get("pre_close") and tr["points"]:
        return (tr["points"][-1][1] - tr["pre_close"]) / tr["pre_close"] * 100
    return None


def _index_curve(tr: Optional[dict], start_ts: int) -> list:
    """Index minute change% vs preClose as a fund curve (weight 100%),
    downsampled to 5-minute buckets."""
    if not tr or not tr.get("pre_close"):
        return []
    pre = tr["pre_close"]
    buckets = {}
    for ts, close in tr["points"]:
        if ts >= start_ts:
            buckets[(ts // 300) * 300] = round((close - pre) / pre * 100, 2)
    return [[ts, pct] for ts, pct in sorted(buckets.items())]


def _active_uids(window: int = 600) -> tuple:
    """(uids with a session heartbeat in the last `window` seconds,
    total session rows). Zero rows (fresh install) -> ([], 0)."""
    try:
        with db() as conn:
            rows = conn.execute(
                "SELECT user_id, last_seen_at FROM sessions").fetchall()
    except Exception:
        return [], 0
    now = datetime.now(timezone.utc)
    active = []
    for r in rows:
        last = _parse_iso(r[1])
        if last is None:
            continue
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        if (now - last).total_seconds() <= window:
            active.append(r[0])
    return sorted(set(active)), len(rows)


# Morning catch-up warm (first-login fix): the quote-warm loop only
# recomputes estimates for users active in the last 10 min, so on a
# quiet morning the cache is empty and the first login of the day pays
# a synchronous cold compute (p50 4-6s, p95 ~30s in prod). Once per
# trading day, in the first cycle after the 09:15 open, also warm users
# active in the last 24h. Serial + batched -- 29 users on a 2-core /
# 962M box take minutes cold, so a few users per batch with a breather
# between batches -- and detached, so the 40s quote-refresh cadence is
# untouched. The "done" flag is in-memory: a restart re-arms it (a
# re-warm is idempotent and bounded).
_MORNING_WARM_START_MIN = 9 * 60 + 15   # 09:15 CN open
_MORNING_WARM_END_MIN = 9 * 60 + 30     # 09:30, market open
_MORNING_WARM_ACTIVE_WINDOW = 86400     # 24h of session heartbeats
_MORNING_WARM_BATCH = 5
_MORNING_WARM_BATCH_GAP_S = 5.0
_morning_warm_done_day = None           # "YYYY-MM-DD" (Asia/Shanghai)
_morning_warm_task = None               # running worker task, if any


def _morning_warm_due(now: Optional[datetime] = None) -> bool:
    """True once per CN trading day, in the first warm cycle after the
    09:15 open (09:15-09:30). Outside that slice, or once done, False.
    `_in_trading_window` already restricts the CN leg to trading days."""
    now = now or datetime.now(CN_TZ)
    if _morning_warm_done_day == now.date().isoformat():
        return False
    mins = now.hour * 60 + now.minute
    return (_MORNING_WARM_START_MIN <= mins < _MORNING_WARM_END_MIN
            and _in_trading_window(now))


async def _morning_warm_estimates(uids, batch=_MORNING_WARM_BATCH,
                                  gap_s=_MORNING_WARM_BATCH_GAP_S,
                                  sleep=asyncio.sleep):
    """Serially warm per-user estimates payloads, `batch` users at a
    time with a `gap_s` breather between batches, so a cold morning
    warm never spikes the box. `sleep` is injectable for tests."""
    warmed = []
    for i, uid in enumerate(uids):
        if i and i % batch == 0:
            await sleep(gap_s)
        await _refresh_estimates(uid)
        warmed.append(uid)
    print(f"[quote-warm] morning warm done for {len(warmed)} users",
          flush=True)
    return warmed


# Cold-start warm inputs (2026-12-22 restart gap): the quote/trends
# warm loops used to build per-fund inputs serially through
# fetch_holdings + fetch_stock_market_map. Holdings had a DB cache,
# the market map did not, so a restart queued ~318 pingzhongdata
# fetches behind the 30/min em_pingzhong budget -- first cycle ~13
# minutes, own minute points missing 10:30-10:42. Now: bulk-read
# both caches from DB (any age; quarterly disclosures), serve stale
# immediately, and refill missing/stale rows in one detached
# budget-paced worker. Only funds with no holdings row at all fetch
# inline (parallel, gate-bounded), so the recorder is back within
# the first cycle after a restart.
_warm_fill_pending: set = set()
_warm_fill_task = None


def _schedule_warm_fill(codes) -> None:
    """Queue codes for background holdings/market-map refill (deduped,
    one serial worker; upstream budgets pace it). No-op without a
    running loop (sync callers in tests)."""
    global _warm_fill_task
    _warm_fill_pending.update(c for c in codes if c)
    if not _warm_fill_pending:
        return
    if _warm_fill_task is not None and not _warm_fill_task.done():
        return
    try:
        _warm_fill_task = asyncio.create_task(_warm_fill_worker())
    except RuntimeError:
        pass


async def _warm_fill_worker():
    while _warm_fill_pending:
        code = _warm_fill_pending.pop()
        try:
            await fetch_holdings(code)
        except Exception:
            pass
        try:
            await fetch_stock_market_map(code, refresh=True)
        except Exception:
            pass


async def _warm_holdings_inputs(tracked: list) -> list:
    """[(tracked_row, holdings_payload, market_map)] for warm loops,
    DB-cache-first (see above). Market map is None when uncached --
    symbol derivation then assumes A/HK/US shapes for this cycle and
    the filler lands the real map for the next one; it is only
    consulted for 6-digit holdings (KR bare-foreign disambiguation),
    so funds without any never queue a pingzhong fetch."""
    codes = [r["fund_code"] for r in tracked]
    hold_rows, mmap_rows = {}, {}
    if codes:
        marks = ",".join("?" * len(codes))
        try:
            with db() as conn:
                hold_rows = {r["fund_code"]: r for r in conn.execute(
                    f"SELECT * FROM holdings_cache WHERE fund_code IN "
                    f"({marks})", codes).fetchall()}
                mmap_rows = {r["fund_code"]: r for r in conn.execute(
                    f"SELECT fund_code, map_json, fetched_at FROM "
                    f"fund_market_map_cache WHERE fund_code IN ({marks})",
                    codes).fetchall()}
        except Exception:
            hold_rows, mmap_rows = {}, {}
    now = time.time()
    out, missing, fill = [], [], []
    for r in tracked:
        code = r["fund_code"]
        memo = _holdings_memo.get(code)
        if memo and now - memo[1] < _HOLDINGS_MEMO_TTL \
                and not memo[0].get("stale"):
            hold = memo[0]
        elif code in hold_rows:
            row = hold_rows[code]
            stale = now - row["fetched_at"] >= HOLDINGS_TTL
            hold = {"holdings": json.loads(row["holdings_json"]),
                    "report_label": row["report_label"],
                    "report_date": row["report_date"],
                    "source": _holding_row_source(row), "stale": stale}
            if stale:
                fill.append(code)
        else:
            hold = None
            missing.append(len(out))
        mmap = None
        hit = _market_map_cache.get(code)
        if hit:
            mmap = hit[0]
            if now - hit[1] >= HOLDINGS_TTL:
                fill.append(code)
        elif code in mmap_rows:
            row = mmap_rows[code]
            try:
                mmap = json.loads(row["map_json"])
            except Exception:
                mmap = None
            if mmap is not None:
                _cache_put(_market_map_cache, code, (mmap, row["fetched_at"]), 1024)
                if now - row["fetched_at"] >= HOLDINGS_TTL:
                    fill.append(code)
        out.append([r, hold, mmap])
    if missing:
        sem = asyncio.Semaphore(4)

        async def _fetch_missing(idx):
            async with sem:
                try:
                    out[idx][1] = await fetch_holdings(
                        out[idx][0]["fund_code"])
                except Exception:
                    out[idx][1] = {"holdings": [], "report_label": None,
                                   "report_date": None, "source": None,
                                   "stale": True}
        await asyncio.gather(*[_fetch_missing(i) for i in missing])
    for r, hold, mmap in out:
        if mmap is None and any(
                re.fullmatch(r"\d{6}", (h.get("code") or "").strip())
                for h in (hold or {}).get("holdings") or []):
            fill.append(r["fund_code"])
    if fill:
        _schedule_warm_fill(fill)
    return [(r, hold, mmap) for r, hold, mmap in out]


async def _quote_warm_once(now: Optional[datetime] = None):
    """One quote-warm cycle (extracted for benchmarking/testing).

    `now` (Asia/Shanghai) is injectable for tests; production passes
    nothing and the current time is used for the morning catch-up."""
    global _morning_warm_done_day, _morning_warm_task
    now_cn = now or datetime.now(CN_TZ)
    # Scope is every tracked fund (watchlist union holdings): a
    # holdings-only fund's stocks must be in the batch quotes too, or
    # its estimate / own minute point / curve tail can never be fresh.
    tracked = _tracked_funds()
    codes = [r["fund_code"] for r in tracked]
    with db() as conn:
        uids = [r[0] for r in conn.execute(
            "SELECT DISTINCT user_id FROM user_funds").fetchall()]
    syms = set()
    warm_uids = []
    morning_uids = []
    minute_points = 0
    if codes:
        per_fund = []
        for r, hold, mmap in await _warm_holdings_inputs(tracked):
            code = r["fund_code"]
            fund_syms = list(await asyncio.gather(*[
                holding_quote_symbol(h, mmap)
                for h in hold["holdings"]]))
            syms.update(s for s in fund_syms if s)
            # Feeder funds: tracking-index quote rides the same batch
            # (DB-cached index only -- no upstream resolve here), so
            # their minute point is as fresh as a holdings fund's.
            index_secid = None
            if _is_feeder(r["fund_name"], hold["holdings"]):
                idx = _fund_index_cached(code)
                if idx:
                    index_secid = idx["secid"]
                    isym = _index_quote_symbol(index_secid)
                    if isym:
                        syms.add(isym)
            per_fund.append({
                "code": code, "name": r["fund_name"],
                "holdings": hold["holdings"], "syms": fund_syms,
                "source": hold.get("source"),
                "report_date": hold.get("report_date"),
                "index_secid": index_secid})
        syms.update(BOND_PROXY_SYMBOLS)  # bond-proxy ETF quotes
        quotes = {}
        if syms:
            async with _quote_refresh_lock:
                quotes = await _refresh_quotes(sorted(syms))
            _wstat("quote_warm", last_run=time.time(),
                   last_result=f"refreshed {len(syms)} symbols for {len(codes)} funds")
            print(f"[quote-warm] refreshed {len(syms)} symbols "
                  f"for {len(codes)} funds", flush=True)
        # Own minute points: one fund-level estimate point per minute
        # bucket, computed from the batch quotes just refreshed (the
        # 40s cycle lands in every minute; the recorder dedupes by
        # bucket). A recorder failure must never break quote warming.
        try:
            minute_points = await _record_fund_minute_points(
                per_fund, quotes if isinstance(quotes, dict) else {},
                now_cn=now_cn if now is not None
                else datetime.now(CN_TZ))
        except Exception as e:
            print(f"[minute-points] record failed: {e!r}", flush=True)
        # Precompute per-user estimates payloads (quotes are hot
        # now) so the first page open after startup is served
        # from cache instead of computing synchronously. Only users
        # active in the last 10 min get a recompute; idle users'
        # funds still get fresh quotes above, and compute on demand
        # (singleflight-protected) when they return. Fresh installs
        # (no sessions yet) warm everyone.
        active, n_sessions = _active_uids()
        warm_uids = [u for u in uids if u in active] if n_sessions else uids
        for uid in warm_uids:
            await _refresh_estimates(uid)
        if warm_uids:
            print(f"[quote-warm] estimates cache refreshed for "
                  f"{len(warm_uids)} users", flush=True)
        # Morning catch-up (once per trading day): the 10-min rule
        # above leaves the cache empty on a quiet morning, so the
        # first login pays a synchronous cold compute. In the first
        # cycle after the 09:15 open, also warm users active in the
        # last 24h (excluding anyone just warmed above). Detached
        # task: the serial warm takes minutes and must not hold up
        # the 40s quote-refresh cadence.
        if _morning_warm_due(now_cn):
            _morning_warm_done_day = now_cn.date().isoformat()
            active24, _ = _active_uids(
                window=_MORNING_WARM_ACTIVE_WINDOW)
            morning_uids = [u for u in uids
                            if u in active24 and u not in warm_uids]
            if morning_uids and (_morning_warm_task is None
                                 or _morning_warm_task.done()):
                _morning_warm_task = asyncio.create_task(
                    _morning_warm_estimates(morning_uids))
                print(f"[quote-warm] morning warm started for "
                      f"{len(morning_uids)} users", flush=True)
    else:
        _wstat("quote_warm", last_run=time.time(),
               last_result="no tracked funds")
    return {"funds": len(codes), "symbols": len(syms), "users": len(uids),
            "active_users": len(warm_uids),
            "morning_warm_users": len(morning_uids),
            "minute_points": minute_points}


async def _quote_warm_loop():
    """Keep the quote cache hot: every 40s refresh quotes for the union of
    holding symbols across all users' watchlists, so page loads never wait
    on Sina. Startup is never blocked; errors are logged and skipped."""
    await asyncio.sleep(5 + random.uniform(0, 5))
    while True:
        try:
            await _quote_warm_once()
        except Exception as e:
            log_error("quote-warm", repr(e))
            _wstat("quote_warm", last_run=time.time(),
                   last_result=f"failed: {e!r}")
            print(f"[quote-warm] failed: {e!r}", flush=True)
        interval = 40 if _in_trading_window() else 300
        _wstat("quote_warm", next_run=time.time() + interval)
        await asyncio.sleep(interval)



# ------------------------------------------------------- estimates warmer
# The quote-warm loop only recomputes payloads for users active in the
# last 10 min, so anyone returning after a longer break opened onto a
# stale payload (served instantly since the SWR change, but still old
# until the background refresh landed). During trading windows this
# loop refreshes payloads for users seen in the last 7 days, most
# recent first, capped to protect the small box.
_EST_WARM_ACTIVE_WINDOW = 7 * 86400    # session heartbeat within 7 days
_EST_WARM_MAX_USERS = 30               # per-cycle cap, most recent first
_EST_WARM_BATCH = 5                    # serial batch before a breather
_EST_WARM_BATCH_GAP_S = 2.0
_EST_WARM_INTERVAL = 50                # seconds between in-window cycles


def _est_warm_uids(limit=_EST_WARM_MAX_USERS,
                   window=_EST_WARM_ACTIVE_WINDOW) -> list:
    """User ids with a session heartbeat in the last `window` seconds,
    most recently active first, capped at `limit`."""
    try:
        with db() as conn:
            rows = conn.execute(
                "SELECT user_id, MAX(last_seen_at) FROM sessions "
                "WHERE last_seen_at IS NOT NULL GROUP BY user_id").fetchall()
    except Exception:
        return []
    now = datetime.now(timezone.utc)
    recent = []
    for uid, last_seen in rows:
        last = _parse_iso(last_seen)
        if last is None:
            continue
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        age = (now - last).total_seconds()
        if age <= window:
            recent.append((age, uid))
    recent.sort()
    return [uid for _age, uid in recent[:limit]]


async def _est_warm_once(now: Optional[datetime] = None,
                         sleep=asyncio.sleep) -> dict:
    """One estimates-warm cycle (extracted for testing, like
    _quote_warm_once). Outside a trading window there is nothing to
    keep hot -- the first opener is served stale-while-revalidate
    anyway -- so the cycle is a no-op. Payloads still fresh and users
    with a refresh already in flight are skipped; the rest refresh
    serially in small batches with a breather, mirroring the morning
    warm's throttling. `sleep` is injectable for tests."""
    now = now or datetime.now(CN_TZ)
    if not _in_trading_window(now):
        return {"warmed": 0, "skipped": 0, "users": 0}
    warmed = skipped = 0
    uids = _est_warm_uids()
    for i, uid in enumerate(uids):
        if i and i % _EST_WARM_BATCH == 0:
            await sleep(_EST_WARM_BATCH_GAP_S)
        if uid in _est_tasks:
            skipped += 1
            continue
        hit = _est_cache.get(uid)
        if hit is not None and time.time() - hit[0] <= _EST_TTL:
            skipped += 1
            continue
        await _refresh_estimates(uid)
        warmed += 1
    return {"warmed": warmed, "skipped": skipped, "users": len(uids)}


async def _est_warm_loop():
    """Keep recently-active users' estimates payloads hot during
    trading windows (~50s cadence), so a page open lands on a fresh
    cache instead of a stale-while-revalidate bridge. Startup is never
    blocked; errors are logged and skipped."""
    await asyncio.sleep(15 + random.uniform(0, 5))
    while True:
        try:
            res = await _est_warm_once()
            _wstat("est_warm", last_run=time.time(),
                   last_result=(f"warmed {res['warmed']} of {res['users']} "
                                f"active users ({res['skipped']} skipped)"))
        except Exception as e:
            log_error("est-warm", repr(e))
            _wstat("est_warm", last_run=time.time(),
                   last_result=f"failed: {e!r}")
            print(f"[est-warm] failed: {e!r}", flush=True)
        interval = _EST_WARM_INTERVAL if _in_trading_window() else 300
        _wstat("est_warm", next_run=time.time() + interval)
        await asyncio.sleep(interval)


# ------------------------------------------------- 宽基资金 etf-flow（决策层一期）
# Broad-based ETF money flow for the market page evidence card: daily net
# subscription of a fixed 20-ETF basket, F5 (5-day net flow / basket size
# at window start) and its 250-day rolling percentile, CSI300 5d/20d legs,
# and the A′/D state (model v0.6, backtested offline; definitions fixed).
# Sources (no Eastmoney push2/push2his — rate-limited):
#   shares  SSE query.sse.com.cn commonQuery (ETF规模, TOT_VOL in 万份)
#           SZSE www.szse.cn ShowReport xlsx (基金规模日频, 份)
#   NAV     Eastmoney lsjz (same source as fetch_nav)
#   CSI300  Sina daily kline (quotes.sina.cn getKLineData scale=240)
#   minutes Sina 5-min kline (scale=5, datalen=1023 ≈ 22 trading days,
#           so the same-progress baseline backfills on first run)
# Pipeline runs 08:30 / 18:30 / 21:00 Beijing (SZSE shares sometimes only
# complete next morning), idempotent upserts, trailing-14-day gap fill.
# A day under 20/20 coverage is stored incomplete and produces NO flow/F5
# numbers (missing stays missing — never padded). History ships as
# data/etf_flow_seed.json (2022-12-01..2026-12-11, tools/
# make_etf_flow_seed.py) and imports on first pipeline run.
ETF_FLOW_SH = ["510300", "510310", "510330", "510050", "510180", "510500",
               "512500", "512100", "560010", "588000", "588080", "510100",
               "515800", "560050"]
ETF_FLOW_SZ = ["159919", "159845", "159629", "159915", "159977", "159901"]
ETF_FLOW_CODES = ETF_FLOW_SH + ETF_FLOW_SZ
ETF_FLOW_SEED_PATH = BASE_DIR / "data" / "etf_flow_seed.json"
ETF_FLOW_SLOTS = ((8, 30), (18, 30), (21, 0))  # Beijing pipeline runs
_ETF_FLOW_SP_CACHE = {"at": 0.0, "today": None, "cum": None}  # same-progress


def _etf_flow_import_seed(conn) -> int:
    """Import the bundled history seed (INSERT OR IGNORE: idempotent, a
    hand-corrected or pipeline-fetched row is never overwritten)."""
    if not ETF_FLOW_SEED_PATH.exists():
        return 0
    with open(ETF_FLOW_SEED_PATH, encoding="utf-8") as f:
        seed = json.load(f)
    dates, names = seed["dates"], seed.get("names") or {}
    rows = []
    for code in seed["codes"]:
        shares, nav = seed["shares"][code], seed["nav"][code]
        rows.extend((dates[i], code, shares[i], nav[i], names.get(code))
                    for i in range(len(dates)))
    before = conn.total_changes
    conn.executemany(
        "INSERT OR IGNORE INTO etf_flow_daily(date, code, shares, nav, name)"
        " VALUES(?,?,?,?,?)", rows)
    conn.executemany(
        "INSERT OR IGNORE INTO etf_flow_index(date, hs300_close) VALUES(?,?)",
        list(zip(seed["hs300_dates"], seed["hs300_close"])))
    return conn.total_changes - before


def _etf_flow_adj_delta(shares, shares_prev, nav, nav_prev):
    """Share change with 份额折算 (split) correction: a split rescales the
    share count and NAV inversely with zero money flow, so the raw delta
    would fake a huge subscription/redemption. Detection mirrors the
    offline backtest exactly (production F5 must equal backtested F5):
    share ratio moves >15% while NAV ratio moves inversely (or >22%
    against it) -> restate prev shares in today's units."""
    sr = shares / shares_prev
    nr = nav / nav_prev
    inv = nav_prev / nav
    if abs(sr - 1) > 0.15 and (abs(sr - inv) / inv < 0.08
                               or (abs(nr - 1) > 0.22 and (sr - 1) * (nr - 1) < 0)):
        return shares - shares_prev * inv
    return shares - shares_prev


def _etf_flow_state(f5_pct, hs300_5d, hs300_20d) -> str:
    """A′ bottom signal / D top warning / none (model v0.6). A′ wins if
    both somehow fire the same day."""
    if f5_pct is None or f5_pct < 90:
        return "none"
    if hs300_5d is not None and hs300_5d <= -0.03:
        return "a_prime"
    if hs300_20d is not None and hs300_20d >= 0.08:
        return "d_warn"
    return "none"


def _etf_flow_recompute(conn) -> int:
    """Rebuild etf_flow_agg from raw daily/index/minute tables. Full
    rebuild (~1000 days x 20 codes) is cheap and keeps F5/percentile
    correct after any backfill. Returns the number of agg rows."""
    raw = {}
    for r in conn.execute(
            "SELECT date, code, shares, nav, name FROM etf_flow_daily"):
        raw.setdefault(r["date"], {})[r["code"]] = r
    index = {r["date"]: r["hs300_close"] for r in conn.execute(
        "SELECT date, hs300_close FROM etf_flow_index")}
    minute = {}
    for r in conn.execute(
            "SELECT date, bucket, cum_amount FROM etf_flow_minute"):
        minute.setdefault(r["date"], {})[r["bucket"]] = r["cum_amount"]
    dates = sorted(raw)
    flow, aum, top, coverage = {}, {}, {}, {}
    for i, d in enumerate(dates):
        day = raw[d]
        have = [c for c in ETF_FLOW_CODES
                if c in day and day[c]["shares"] is not None
                and day[c]["nav"] is not None]
        coverage[d] = len(have)
        if len(have) < len(ETF_FLOW_CODES):
            continue
        aum[d] = sum(day[c]["shares"] * day[c]["nav"] for c in ETF_FLOW_CODES)
        if i == 0:
            continue
        prev = raw[dates[i - 1]]
        if coverage[dates[i - 1]] < len(ETF_FLOW_CODES):
            continue
        per_code = {}
        for c in ETF_FLOW_CODES:
            delta = _etf_flow_adj_delta(day[c]["shares"], prev[c]["shares"],
                                        day[c]["nav"], prev[c]["nav"])
            per_code[c] = delta * day[c]["nav"]
        flow[d] = sum(per_code.values())
        tc = max(per_code, key=lambda c: per_code[c])
        top[d] = (tc, day[tc]["name"], per_code[tc])
    f5 = {}
    for i, d in enumerate(dates):
        if i < 5:
            continue
        win = dates[i - 4:i + 1]
        if all(w in flow for w in win) and dates[i - 5] in aum:
            f5[d] = sum(flow[w] for w in win) / aum[dates[i - 5]]
    f5_dates = [d for d in dates if d in f5]
    rows = []
    now = time.time()
    for i, d in enumerate(dates):
        complete = 1 if d in flow else 0
        pct = None
        if d in f5:
            j = f5_dates.index(d)
            if j >= 249:
                window = [f5[x] for x in f5_dates[j - 249:j + 1]]
                pct = 100.0 * sum(1 for v in window if v <= f5[d]) / 250
        def _leg(n):
            if i < n or d not in index or dates[i - n] not in index:
                return None
            return index[d] / index[dates[i - n]] - 1
        hs5, hs20 = _leg(5), _leg(20)
        mins = minute.get(d) or {}
        day_amount = mins.get("15:00")
        tail = None
        if day_amount and "14:30" in mins:
            tail = (day_amount - mins["14:30"]) / day_amount
        tc, tname, tflow = top.get(d, (None, None, None))
        rows.append((
            d, coverage[d], complete,
            flow.get(d), tc, tname, tflow, aum.get(d),
            f5.get(d), pct, hs5, hs20,
            _etf_flow_state(pct, hs5, hs20) if complete else None,
            tail, day_amount, now))
    conn.execute("DELETE FROM etf_flow_agg")
    conn.executemany(
        "INSERT INTO etf_flow_agg(date, coverage, complete, net_flow,"
        " top_code, top_name, top_flow, aum, f5, f5_pct, hs300_5d,"
        " hs300_20d, state, tail_ratio, day_amount, updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    return len(rows)


def _etf_flow_parse_sse(payload) -> dict:
    """SSE commonQuery JSON -> {code: (shares, name)}; TOT_VOL is 万份.
    An unpublished date returns an empty result list."""
    out = {}
    for row in (payload or {}).get("result") or []:
        code = str(row.get("SEC_CODE") or "").strip()
        if code in ETF_FLOW_SH:
            try:
                out[code] = (float(row["TOT_VOL"]) * 10000,
                             str(row.get("SEC_NAME") or "").strip() or None)
            except (TypeError, ValueError):
                pass
    return out


def _etf_flow_parse_szse_xlsx(content: bytes) -> dict:
    """SZSE ShowReport xlsx (inline strings) -> {date: {code: (shares,
    name)}}. Stdlib zip/XML only — no openpyxl in production deps."""
    import xml.etree.ElementTree as ET
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        root = ET.fromstring(z.read("xl/worksheets/sheet1.xml"))
    out = {}
    for row in root.iter(ns + "row"):
        cells = []
        for c in row.findall(ns + "c"):
            t = c.find(ns + "is/" + ns + "t")
            if t is None:
                t = c.find(ns + "v")
            cells.append((t.text or "").strip() if t is not None else "")
        if len(cells) < 4:
            continue
        d, code, name, shares = cells[0], cells[1], cells[2], cells[3]
        if code in ETF_FLOW_SZ and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
            try:
                out.setdefault(d, {})[code] = (
                    float(shares.replace(",", "")), name or None)
            except ValueError:
                pass
    return out


def _etf_flow_parse_sina_kline(text: str) -> list:
    """Sina getKLineData JSONP -> list of bar dicts ([] on null/empty)."""
    m = re.search(r"=\((\[.*\])\);?\s*$", (text or "").strip(), re.S)
    if not m:
        return []
    try:
        return json.loads(m.group(1))
    except ValueError:
        return []


async def _etf_flow_fetch_sse(day: str) -> dict:
    url = ("https://query.sse.com.cn/commonQuery.do?isPagination=true"
           "&pageHelp.pageSize=10000&pageHelp.pageNo=1&pageHelp.beginPage=1"
           "&pageHelp.cacheSize=1&pageHelp.endPage=1"
           "&sqlId=COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L"
           f"&STAT_DATE={day}")
    resp = await upstream_get(url, referer="https://www.sse.com.cn/",
                              timeout=20)
    return _etf_flow_parse_sse(resp.json())


async def _etf_flow_fetch_szse(start: str, end: str) -> dict:
    url = ("https://www.szse.cn/api/report/ShowReport?SHOWTYPE=xlsx"
           "&CATALOGID=scsj_fund_jjgm&TABKEY=tab1"
           f"&txtStart={start}&txtEnd={end}&jjlb=ETF&random=0.42")
    resp = await upstream_get(
        url, referer="https://www.szse.cn/market/fund/volume/etf/index.html",
        timeout=30)
    return _etf_flow_parse_szse_xlsx(resp.content)


async def _etf_flow_fetch_nav(code: str) -> dict:
    """{date: dwjz} for recent days via Eastmoney lsjz (fetch_nav's
    source, wider page); fetch_nav (with fuyao fallback) as backstop
    for the latest print."""
    try:
        resp = await upstream_get(
            "https://api.fund.eastmoney.com/f10/lsjz"
            f"?fundCode={code}&pageIndex=1&pageSize=15",
            referer=f"https://fund.eastmoney.com/f10/jjjz_{code}.html")
        items = resp.json()["Data"]["LSJZList"]
        return {it["FSRQ"]: float(it["DWJZ"]) for it in items if it.get("DWJZ")}
    except Exception:
        nav = await fetch_nav(code)
        out = {}
        if nav.get("nav_date") and nav.get("dwjz"):
            out[nav["nav_date"]] = float(nav["dwjz"])
        if nav.get("prev_nav_date") and nav.get("prev_dwjz"):
            out[nav["prev_nav_date"]] = float(nav["prev_dwjz"])
        return out


async def _etf_flow_fetch_hs300() -> dict:
    url = ("https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_x=/"
           "CN_MarketDataService.getKLineData?symbol=sh000300&scale=240"
           "&ma=no&datalen=30")
    resp = await upstream_get(url, referer="https://finance.sina.com.cn/",
                              timeout=20)
    return {b["day"][:10]: float(b["close"])
            for b in _etf_flow_parse_sina_kline(resp.text)}


async def _etf_flow_fetch_minutes(code: str) -> list:
    """5-min bars [(date, 'HH:MM', amount)] for one ETF, ~22 trading
    days deep (Sina datalen cap 1023)."""
    sym = ("sh" if code in ETF_FLOW_SH else "sz") + code
    url = ("https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_x=/"
           f"CN_MarketDataService.getKLineData?symbol={sym}&scale=5"
           "&ma=no&datalen=1023")
    resp = await upstream_get(url, referer="https://finance.sina.com.cn/",
                              timeout=20)
    out = []
    for b in _etf_flow_parse_sina_kline(resp.text):
        day = str(b.get("day") or "")
        if len(day) >= 16:
            out.append((day[:10], day[11:16], float(b.get("amount") or 0)))
    return out


def _etf_flow_basket_cum(per_code: dict) -> dict:
    """{code: [(date, bucket, amount)]} -> {date: {bucket: cum_amount}}
    for days where every code has a near-full session (>=40 of 48
    buckets); a code missing a bucket carries its last cumulative."""
    by_day = {}
    for code, bars in per_code.items():
        days = {}
        for d, bucket, amount in bars:
            days.setdefault(d, {})[bucket] = amount
        for d, buckets in days.items():
            if len(buckets) >= 40:
                by_day.setdefault(d, {})[code] = buckets
    out = {}
    for d, codes in by_day.items():
        if len(codes) < len(ETF_FLOW_CODES):
            continue
        buckets = sorted({b for cb in codes.values() for b in cb})
        cum = {c: 0.0 for c in codes}
        curve = {}
        for bucket in buckets:
            for c, cb in codes.items():
                cum[c] += cb.get(bucket, 0.0)
            curve[bucket] = sum(cum.values())
        out[d] = curve
    return out


def _etf_flow_upsert_daily(conn, day, code, shares=None, nav=None, name=None):
    conn.execute(
        "INSERT INTO etf_flow_daily(date, code, shares, nav, name)"
        " VALUES(?,?,?,?,?)"
        " ON CONFLICT(date, code) DO UPDATE SET"
        " shares=COALESCE(excluded.shares, shares),"
        " nav=COALESCE(excluded.nav, nav),"
        " name=COALESCE(excluded.name, name)",
        (day, code, shares, nav, name))


async def _etf_flow_once(now: Optional[datetime] = None) -> dict:
    """One pipeline run: seed if empty, gap-fill the trailing 14 days,
    refresh minute baseline, rebuild aggregates. Errors per source are
    logged and skipped — a partial day stays incomplete, never padded."""
    now = now or datetime.now(CN_TZ)
    today = now.date()
    with db() as conn:
        empty = conn.execute(
            "SELECT COUNT(*) AS n FROM etf_flow_daily").fetchone()["n"] == 0
        seeded = _etf_flow_import_seed(conn) if empty else 0
        have = {(r["date"], r["code"]) for r in conn.execute(
            "SELECT date, code FROM etf_flow_daily"
            " WHERE shares IS NOT NULL AND nav IS NOT NULL")}
    want = []
    for back in range(14, -1, -1):
        d = today - timedelta(days=back)
        if _is_cn_trading_day(d):
            want.append(d.isoformat())
    missing = [d for d in want
               if sum(1 for c in ETF_FLOW_CODES if (d, c) in have)
               < len(ETF_FLOW_CODES)]
    fetched = {"sse": 0, "szse": 0, "nav": 0}
    if missing:
        for d in missing:
            try:
                got = await _etf_flow_fetch_sse(d)
                with db() as conn:
                    for code, (shares, name) in got.items():
                        _etf_flow_upsert_daily(conn, d, code,
                                               shares=shares, name=name)
                fetched["sse"] += len(got)
            except Exception as e:
                log_error("etf-flow", f"sse {d}: {e!r}")
            await asyncio.sleep(0.3)
        try:
            got = await _etf_flow_fetch_szse(missing[0], missing[-1])
            with db() as conn:
                for d, codes in got.items():
                    if d in missing:
                        for code, (shares, name) in codes.items():
                            _etf_flow_upsert_daily(conn, d, code,
                                                   shares=shares, name=name)
                            fetched["szse"] += 1
        except Exception as e:
            log_error("etf-flow", f"szse: {e!r}")
        for code in ETF_FLOW_CODES:
            if all((d, code) in have for d in missing):
                continue
            try:
                navs = await _etf_flow_fetch_nav(code)
                with db() as conn:
                    for d, nav in navs.items():
                        if d in missing:
                            _etf_flow_upsert_daily(conn, d, code, nav=nav)
                            fetched["nav"] += 1
            except Exception as e:
                log_error("etf-flow", f"nav {code}: {e!r}")
            await asyncio.sleep(0.2)
    try:
        closes = await _etf_flow_fetch_hs300()
        with db() as conn:
            conn.executemany(
                "INSERT INTO etf_flow_index(date, hs300_close) VALUES(?,?)"
                " ON CONFLICT(date) DO UPDATE SET"
                " hs300_close=excluded.hs300_close",
                list(closes.items()))
    except Exception as e:
        log_error("etf-flow", f"hs300: {e!r}")
    async def _minutes_or_none(code):
        try:
            return code, await _etf_flow_fetch_minutes(code)
        except Exception as e:
            log_error("etf-flow", f"minutes {code}: {e!r}")
            return code, None
    per_code = {c: bars for c, bars in await asyncio.gather(
        *(_minutes_or_none(c) for c in ETF_FLOW_CODES)) if bars}
    curves = _etf_flow_basket_cum(per_code) if len(per_code) == 20 else {}
    with db() as conn:
        for d, curve in curves.items():
            conn.executemany(
                "INSERT INTO etf_flow_minute(date, bucket, cum_amount)"
                " VALUES(?,?,?) ON CONFLICT(date, bucket) DO UPDATE SET"
                " cum_amount=excluded.cum_amount",
                [(d, b, v) for b, v in curve.items()])
        _etf_flow_recompute(conn)
        latest = conn.execute(
            "SELECT date, coverage, complete, state FROM etf_flow_agg"
            " ORDER BY date DESC LIMIT 1").fetchone()
    return {"seeded": seeded, "missing": missing, "fetched": fetched,
            "minute_days": len(curves),
            "latest": dict(latest) if latest else None}


def _etf_flow_next_slot(now: datetime) -> datetime:
    for h, m in ETF_FLOW_SLOTS:
        slot = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if slot > now:
            return slot
    h, m = ETF_FLOW_SLOTS[0]
    return (now + timedelta(days=1)).replace(
        hour=h, minute=m, second=0, microsecond=0)


async def _etf_flow_loop():
    """宽基资金 pipeline: catch-up run shortly after startup (seed
    import + gap fill + minute baseline backfill), then 08:30/18:30/
    21:00 Beijing. Startup never blocks; errors logged and skipped."""
    await asyncio.sleep(20 + random.uniform(0, 5))
    while True:
        try:
            res = await _etf_flow_once()
            latest = res["latest"] or {}
            _wstat("etf_flow", last_run=time.time(),
                   last_result=(f"{latest.get('date')} coverage "
                                f"{latest.get('coverage')}/20 state "
                                f"{latest.get('state')}"))
        except Exception as e:
            log_error("etf-flow", repr(e))
            _wstat("etf_flow", last_run=time.time(),
                   last_result=f"failed: {e!r}")
            print(f"[etf-flow] failed: {e!r}", flush=True)
        nxt = _etf_flow_next_slot(datetime.now(CN_TZ))
        _wstat("etf_flow", next_run=nxt.timestamp())
        await asyncio.sleep(max(30.0, (nxt - datetime.now(CN_TZ)).total_seconds()))



def _barometer_has_date(day: str) -> bool:
    with db() as conn:
        row = conn.execute(
            "SELECT 1 FROM barometer_daily WHERE date=?", (day,)).fetchone()
    return row is not None


def _barometer_table_empty() -> bool:
    with db() as conn:
        row = conn.execute(
            "SELECT 1 FROM barometer_daily LIMIT 1").fetchone()
    return row is None


def _barometer_due(now: datetime, has_today: bool,
                   table_empty: bool = False) -> bool:
    """每交易日 16:30（北京时间）跑一次；启动时当日无数据且已过
    16:30 补跑。非交易日不跑（barometer trading_calendar 口径）。
    例外：barometer_daily 全空（新部署/历史迁移失败）时不分交易日
    立即跑一轮，pipeline 按最近交易日打分，免得周末部署后卡片
    一直「数据准备中」；表非空后维持原门控。"""
    if table_empty:
        return True
    return (_barometer_is_trading_day(now.date())
            and (now.hour, now.minute) >= (16, 30) and not has_today)


def _barometer_next_slot(now: datetime) -> datetime:
    day = now.date()
    for _ in range(370):
        slot = datetime(day.year, day.month, day.day, 16, 30, tzinfo=CN_TZ)
        if slot > now and _barometer_is_trading_day(day):
            return slot
        day += timedelta(days=1)
    return now + timedelta(days=1)


async def _barometer_loop():
    """大A晴雨表 pipeline: startup legacy-history import (old sj2:6000,
    no-op once data exists) + catch-up run when due (immediately on
    first deploy while barometer_daily is empty, any weekday), then
    each trading day 16:30 Beijing. Collection is sync urllib in a
    thread; startup never blocks; errors logged and skipped (no
    partial daily write)."""
    await asyncio.sleep(25 + random.uniform(0, 5))
    try:
        imported = await asyncio.to_thread(
            _barometer_runner.import_legacy_only, DB_PATH)
        if imported:
            _wstat("barometer", last_run=time.time(),
                   last_result=f"imported {imported} legacy points")
    except Exception as e:
        log_error("barometer", f"legacy import: {e!r}")
    while True:
        now = datetime.now(CN_TZ)
        try:
            if _barometer_due(now, _barometer_has_date(now.date().isoformat()),
                              _barometer_table_empty()):
                res = await asyncio.to_thread(
                    _barometer_runner.run_once, DB_PATH, now)
                _wstat("barometer", last_run=time.time(),
                       last_result=(f"{res['date']} composite "
                                    f"{res['composite']} confidence "
                                    f"{res['confidence']}"))
        except Exception as e:
            log_error("barometer", repr(e))
            _wstat("barometer", last_run=time.time(),
                   last_result=f"failed: {e!r}")
            print(f"[barometer] failed: {e!r}", flush=True)
        nxt = _barometer_next_slot(datetime.now(CN_TZ))
        _wstat("barometer", next_run=nxt.timestamp())
        await asyncio.sleep(max(30.0, (nxt - datetime.now(CN_TZ)).total_seconds()))


def _etf_flow_baseline(conn, before_date: str) -> dict:
    """{bucket: mean cum_amount} over the last 20 complete minute days
    strictly before before_date, plus how many such days exist."""
    days = [r["date"] for r in conn.execute(
        "SELECT date FROM etf_flow_minute WHERE bucket='15:00'"
        " AND date < ? ORDER BY date DESC LIMIT 20", (before_date,))]
    if len(days) < 20:
        return {"days": len(days), "curve": None}
    sums, counts = {}, {}
    marks = ",".join("?" * len(days))
    for r in conn.execute(
            f"SELECT bucket, cum_amount FROM etf_flow_minute"
            f" WHERE date IN ({marks})", days):
        sums[r["bucket"]] = sums.get(r["bucket"], 0.0) + r["cum_amount"]
        counts[r["bucket"]] = counts.get(r["bucket"], 0) + 1
    curve = {b: sums[b] / counts[b] for b in sums if counts[b] == 20}
    return {"days": 20, "curve": curve}


async def _etf_flow_same_progress(now: Optional[datetime] = None) -> dict:
    """同进度成交倍数: today's cumulative basket turnover up to the last
    completed 5-min bucket / mean of the prior 20 trading days at the
    same bucket. Display-only volume gauge (thresholds unvalidated —
    no trigger line, never feeds the state). Null + baseline_days
    until 20 baseline days exist (Sina 5-min depth backfills them)."""
    now = now or datetime.now(CN_TZ)
    today = now.date().isoformat()
    cum = None
    if _is_cn_trading_day(now.date()) and (now.hour, now.minute) >= (9, 35):
        cache = _ETF_FLOW_SP_CACHE
        if cache["today"] == today and time.time() - cache["at"] < 60:
            cum = cache["cum"]
        else:
            async def _minutes_or_none(code):
                try:
                    return code, await _etf_flow_fetch_minutes(code)
                except Exception:
                    return code, None
            per_code = {c: bars for c, bars in await asyncio.gather(
                *(_minutes_or_none(c) for c in ETF_FLOW_CODES)) if bars}
            curves = _etf_flow_basket_cum(per_code) if len(per_code) == 20 else {}
            cum = curves.get(today)
            if cum:
                cache.update(at=time.time(), today=today, cum=cum)
    with db() as conn:
        if not cum:
            row = conn.execute(
                "SELECT MAX(date) AS d FROM etf_flow_minute"
                " WHERE bucket='15:00'").fetchone()
            latest = row["d"] if row else None
            if latest:
                cum = {r["bucket"]: r["cum_amount"] for r in conn.execute(
                    "SELECT bucket, cum_amount FROM etf_flow_minute"
                    " WHERE date=?", (latest,))}
                today = latest
        base = _etf_flow_baseline(conn, today) if cum else {"days": 0,
                                                            "curve": None}
    if not cum or not base["curve"]:
        return {"ratio": None, "bucket": None, "date": None,
                "baseline_days": base["days"]}
    bucket = max(cum)
    mean = base["curve"].get(bucket)
    if not mean:
        return {"ratio": None, "bucket": None, "date": None,
                "baseline_days": base["days"]}
    return {"ratio": round(cum[bucket] / mean, 3), "bucket": bucket,
            "date": today, "baseline_days": 20}


async def _jittered(coro):
    """Stagger warm-loop upstream fetches with a random 0-0.3s delay so a
    whole watchlist's worth of requests doesn't burst at once (v1.4.0)."""
    await asyncio.sleep(random.uniform(0, 0.3))
    return await coro


_last_trends_prune_at = 0.0


def _maybe_prune_trends_cache():
    """Hourly gate for _prune_trends_cache (2026-12-24): it ran on
    every 60s rotation tick and, without a date index, full-scanned
    the 200MB table each time (~1.9s blocking the event loop).
    The date index (idx_stock_trends_cache_date) plus hourly
    cadence makes it negligible; also trims unbounded in-memory
    caches on the same cadence."""
    global _last_trends_prune_at
    now = time.time()
    if now - _last_trends_prune_at < 3600:
        return None
    _last_trends_prune_at = now
    _prune_memory_caches()
    return _prune_trends_cache()


def _prune_memory_caches():
    """Cap/TTL-trim in-memory caches that only ever grew
    (2026-12-24 memory hotspot: RSS 100MB fresh -> 232MB after
    19.5h on a 1GB box). Caps are far above the live working set
    (~780 rotation secids, ~318 tracked funds, 101 users)."""
    now = time.time()
    for cache, cap in ((_est_cache, 256), (_series_cache, 256),
                       (_market_map_cache, 1024),
                       (_bk_today_cache, 1024), (_bk_last_cache, 1024),
                       (_ftype_memo, 4096), (_holdings_memo, 1024)):
        try:
            _trim_cache(cache, cap)
        except Exception:
            pass
    for cache in (_est_cache, _series_cache):
        for k in [k for k, v in list(cache.items())
                  if now - v[0] > 3600]:
            cache.pop(k, None)
    quotes = _quote_cache.get("quotes") or {}
    _trim_cache(quotes, 5000)


def _prune_trends_cache():
    """Drop minute-trends rows older than 30 days (v1.4.9+): curves only
    ever read today, beta uses daily klines, so older rows are dead
    weight (~2.6MB/day at ~260 secids). Keeps total DB near 100MB."""
    cutoff = (datetime.now(CN_TZ) - timedelta(days=30)).strftime("%Y-%m-%d")
    with db() as conn:
        cur = conn.execute(
            "DELETE FROM stock_trends_cache WHERE date < ?", (cutoff,))
        return cur.rowcount


# ------------------------------------------------- base curve + own points
# 2026-12-18 mechanism (Tristan): every tracked fund (watchlist union
# holdings, all users) must open with a curve whose tail is minute-
# fresh, without one Tencent request per holding on page open.
#   base curve   holdings' minute trends, force-refreshed by the
#                rotation below once per 15 minutes per secid;
#   own points   fund-level estimate recorded every minute from the
#                batch quotes (fund_minute_points, same SQLite),
#                filling only the tail after the base curve's last
#                point when /api/history/today merges the series.
# A missed minute / restart gap is covered by the base curve; with no
# own points the series behaves exactly as before this mechanism.

def _tracked_funds() -> list:
    """[{fund_code, fund_name}] for every fund anyone watches or holds
    (deduped across users). Name comes from a watchlist row when one
    exists (holdings rows carry no name); holdings-only funds fall
    back to the bare code, which still feeder-detects via empty
    holdings. This is the scope of the trends rotation, the batch
    quote warm and the minute-point recorder."""
    with db() as conn:
        names = {}
        for r in conn.execute(
                "SELECT fund_code, fund_name FROM user_funds").fetchall():
            if r["fund_name"] and r["fund_name"] != r["fund_code"]:
                names.setdefault(r["fund_code"], r["fund_name"])
        codes = {r[0] for r in conn.execute(
            "SELECT DISTINCT fund_code FROM user_funds").fetchall()}
        codes |= {r[0] for r in conn.execute(
            "SELECT DISTINCT fund_code FROM user_holdings").fetchall()}
    return [{"fund_code": c, "fund_name": names.get(c, c)}
            for c in sorted(codes)]


def _index_quote_symbol(secid: Optional[str]) -> Optional[str]:
    """Sina batch-quote symbol for a tracking-index secid, or None.

    A-share indexes quote on Sina exactly like stocks (sh000300 /
    sz399006, same field layout the A-share parser already handles),
    so a feeder fund's minute estimate can ride the batch quotes
    instead of a per-index trends request. CSI (2.), HK (116.) and
    US (105-107) index secids have no verified Sina symbol here and
    keep the trends-latest fallback."""
    if not secid:
        return None
    prefix, _, code = secid.partition(".")
    if prefix == "1" and re.fullmatch(r"\d{6}", code):
        return "sh" + code
    if prefix == "0" and re.fullmatch(r"\d{6}", code):
        return "sz" + code
    return None


def _fund_index_cached(code: str) -> Optional[dict]:
    """{index_name, secid} from fund_index_map only (never upstream):
    the quote warm / recorder must not turn a cache miss into an F10
    fetch; /api/estimates and the series compute resolve and cache it
    through resolve_fund_index as before."""
    hit = _memo_get("fund_index", code)
    if hit is not _MISS:
        return hit
    try:
        with db() as conn:
            row = conn.execute(
                "SELECT index_name, secid FROM fund_index_map "
                "WHERE fund_code=?", (code,)).fetchone()
    except Exception:
        return None
    if row and row["secid"]:
        return _memo_put("fund_index", code,
                         {"index_name": row["index_name"],
                          "secid": row["secid"]})
    return _memo_put("fund_index", code, None)


def _merge_own_points(base_pts: list, own_pts: list,
                      now_ts: Optional[float] = None) -> list:
    """Base curve + own minute points strictly after its last point.

    The base (Tencent/Eastmoney/Yahoo trends) is authoritative where
    it exists: own points at or before the base tail are dropped, so
    a rotation refresh naturally supersedes the own tail it covers
    and no timestamp is ever duplicated. With no base, the own
    points are the curve (restart / rotation not caught up yet).
    Base points stamped in the future (pre-open template tail, e.g.
    15:00 at 10:00) are dropped first when now_ts is given -- a
    future tail would otherwise swallow every own point all day
    (2026-12-18 poison rows; payload cleaning is the primary guard,
    this covers a cached series computed before the fix)."""
    base = [list(p) for p in (base_pts or [])
            if now_ts is None or p[0] <= now_ts + _TRENDS_FUTURE_TOLERANCE]
    if not own_pts:
        return base
    if not base:
        return [list(p) for p in own_pts]
    tail_ts = base[-1][0]
    return base + [list(p) for p in own_pts if p[0] > tail_ts]


def _prune_fund_minute_points(now_ts: Optional[float] = None) -> int:
    """Drop own minute points older than the keep window (~5 days:
    covers a weekend-spanning QDII session window with margin)."""
    cutoff = int((now_ts or time.time())
                 - _FUND_MINUTE_POINT_KEEP_DAYS * 86400)
    with db() as conn:
        cur = conn.execute(
            "DELETE FROM fund_minute_points WHERE ts < ?", (cutoff,))
        return cur.rowcount


# Regular-session segments for the markets the frontend session
# mirror (_market_session) does not cover; A/HK/US reuse that mirror
# so holiday / early-close handling stays single-sourced.
_MINUTE_POINT_SESSIONS = {
    "JP": ("Asia/Tokyo", ((540, 690), (750, 930))),
    "KR": ("Asia/Seoul", ((540, 930),)),
    "TW": ("Asia/Taipei", ((540, 810),)),
}


def _market_trading_now(market: str, now_cn: datetime) -> bool:
    """True while `market` (A/HK/US/JP/KR/TW) is in regular session."""
    if market in ("A", "HK", "US"):
        return _market_session(market.lower(), now_cn) == "trading"
    spec = _MINUTE_POINT_SESSIONS.get(market)
    if not spec:
        return False
    local = now_cn.astimezone(ZoneInfo(spec[0]))
    if local.weekday() >= 5:
        return False
    mins = local.hour * 60 + local.minute
    return any(o <= mins < c for o, c in spec[1])


def _holding_markets(holdings: list) -> set:
    markets = set()
    for h in holdings or []:
        m = (h.get("market") or "").strip().upper()
        markets.add(m if m in ("A", "HK", "US", "JP", "KR", "TW")
                    else market_of_holding(h.get("code")))
    return markets


def _index_market(secid: Optional[str]) -> Optional[str]:
    prefix = (secid or "").split(".", 1)[0]
    return {"0": "A", "1": "A", "2": "A", "116": "HK",
            "105": "US", "106": "US", "107": "US"}.get(prefix)


_minute_point_last_ts = 0   # minute bucket already recorded


async def _record_fund_minute_points(per_fund: list, quotes: dict,
                                     now_cn: Optional[datetime] = None) -> int:
    """Record one fund-level estimate point per tracked fund for the
    current minute, from the batch quotes just refreshed.

    per_fund entries: {code, name, holdings, syms, source,
    report_date, index_secid} (built by _quote_warm_once). The value
    is the card estimate at that minute -- same _live_est_pct +
    TrueNAV 1.3 theme blend + beta calibration, same feeder-index /
    bond-proxy branches, same pre-open / holiday / overseas-quality
    guards -- so the own tail and the card number are one口径, and
    the series final live point continues it seamlessly.

    Only funds with a market in regular session record (A/HK/US via
    the session mirror, JP/KR/TW via their segments; feeder funds by
    their index market, bond funds by the A-share proxy). Inputs that
    would need an upstream fetch on a cache miss (fund type, stock
    position, beta, tracking index) are read from their DB caches
    only: the recorder adds no upstream requests beyond the batch
    quotes (theme bk changes reuse the 60s bk cache the estimates
    path already keeps hot, and only during the CN session).
    Returns the number of points written; one bucket per minute."""
    global _minute_point_last_ts
    now_cn = now_cn or datetime.now(CN_TZ)
    minute_ts = int(now_cn.timestamp()) // 60 * 60
    if minute_ts <= _minute_point_last_ts:
        return 0
    if not isinstance(quotes, dict):
        quotes = {}
    us_holiday_today = now_cn.astimezone(ET_TZ).date() in US_HOLIDAYS

    # Fund types from cache first: a bond fund's holdings are bonds
    # (no trading market of their own), so its session is the proxy
    # ETF's A-share session -- the type decides that candidacy.
    all_codes = [f["code"] for f in per_fund]
    ftypes = {}
    if all_codes:
        marks0 = ",".join("?" * len(all_codes))
        try:
            with db() as conn:
                ftypes = {r["fund_code"]: r["ftype"] for r in conn.execute(
                    f"SELECT fund_code, ftype FROM fund_type_cache "
                    f"WHERE fund_code IN ({marks0})", all_codes).fetchall()}
        except Exception:
            ftypes = {}
    # Candidate filter first (cheap, no upstream): session + guards.
    cands = []
    for f in per_fund:
        holdings = f.get("holdings") or []
        coverage = sum(h.get("weight") or 0 for h in holdings)
        feeder = coverage == 0 and _is_feeder(f.get("name"), holdings)
        if feeder:
            market = _index_market(f.get("index_secid"))
            if not market or not _market_trading_now(market, now_cn):
                continue
            if market == "US" and us_holiday_today:
                continue
        elif holdings:
            if _preopen_no_us(now_cn, holdings) or \
                    _cn_closed_no_us(now_cn, holdings) or \
                    _us_holiday_fund(now_cn.astimezone(ET_TZ), holdings):
                continue
            if not any(_market_trading_now(m, now_cn)
                       for m in _holding_markets(holdings)):
                # Bond fund: proxy-ETF (A-share) session decides.
                if not (_is_bond_proxy_ftype(ftypes.get(f["code"]))
                        and _market_trading_now("A", now_cn)):
                    continue
        else:
            continue    # no holdings, not a feeder: nothing to estimate
        cands.append((f, coverage, feeder))
    if not cands:
        _minute_point_last_ts = minute_ts
        return 0

    codes = [f["code"] for f, _, _ in cands]
    marks = ",".join("?" * len(codes))
    with db() as conn:
        spos = {r["fund_code"]: r["stock_pct"] for r in conn.execute(
            f"SELECT fund_code, stock_pct FROM fund_stock_position "
            f"WHERE fund_code IN ({marks})", codes).fetchall()}
        betas = {r["fund_code"]: dict(r) for r in conn.execute(
            f"SELECT * FROM fund_beta WHERE fund_code IN ({marks})",
            codes).fetchall()}
        try:
            bond_betas = {r["fund_code"]: dict(r) for r in conn.execute(
                f"SELECT * FROM fund_bond_beta WHERE fund_code IN ({marks})",
                codes).fetchall()}
        except Exception:
            bond_betas = {}
        main_themes = _stock_main_themes(
            conn, sorted({h["code"] for f, _, _ in cands
                          for h in (f.get("holdings") or [])
                          if h.get("code")}))
    # Theme blend only while the CN session can make bk is_today;
    # overnight / JP-KR-only minutes keep the disclosed-average fill,
    # exactly as _theme_blend_changes would return None then anyway.
    theme_change = {}
    mins = now_cn.hour * 60 + now_cn.minute
    if _is_cn_trading_day(now_cn.date()) and mins >= 570:
        theme_change = await _theme_blend_changes({
            f["code"]: _fund_theme_weights(
                f.get("holdings") or [], main_themes)[:3]
            for f, _, _ in cands})

    rows = []
    for f, coverage, feeder in cands:
        code, holdings, syms = f["code"], f.get("holdings") or [], \
            f.get("syms") or []
        ftype = ftypes.get(code) or ""
        is_mrf = ftype == "香港互认基金" or code[:3] in ("968", "969")
        est_pct = None
        feeder_applied = bond_applied = False
        if feeder:
            sym = _index_quote_symbol(f.get("index_secid"))
            q = quotes.get(sym) if sym else None
            if q and q.get("change_pct") is not None:
                est_pct, feeder_applied = q["change_pct"], True
            else:
                # No batch-quote symbol (CSI/HK/US index): latest
                # cached trends point, DB only -- the rotation keeps
                # it within one cycle, the point still lands.
                tr = None
                try:
                    with db() as conn:
                        row = conn.execute(
                            "SELECT payload, fetched_at FROM "
                            "stock_trends_cache "
                            "WHERE secid=? AND date=?",
                            (f.get("index_secid"),
                             now_cn.strftime("%Y-%m-%d"))).fetchone()
                    tr = _usable_trends_payload(
                        f.get("index_secid"),
                        now_cn.strftime("%Y-%m-%d"),
                        json.loads(row["payload"]),
                        fetched_at=row["fetched_at"]) if row else None
                except Exception:
                    tr = None
                chg = _index_latest_chg(tr)
                if chg is not None:
                    est_pct, feeder_applied = chg, True
        else:
            est_pct, _ = _live_est_pct(
                holdings, syms, quotes, spos.get(code),
                theme_change=theme_change.get(code))
            bond_got = None
            if _is_bond_proxy_ftype(ftype):
                _bname, _bbench, _bhold = _bond_context(
                    code, f.get("name") or "")
                bond_got = _bond_proxy_estimate(
                    _quoted_weight(holdings, syms, quotes), ftype, quotes,
                    _bname, _bbench, bond_betas.get(code), now_cn=now_cn,
                    holdings=_bhold)
            if bond_got is not None:
                # Bond-proxy point only in the A session (the proxy
                # ETF's market); a bond fund whose holdings somehow
                # put it in another session records nothing then.
                # Value is the calibrated estimate (clamp + alpha
                # progress + beta), same as the card at this minute.
                if not _market_trading_now("A", now_cn):
                    continue
                est_pct, bond_applied = bond_got[1], True
                _ensure_beta(code)
            if est_pct is not None and f.get("source") == "overseas" \
                    and not bond_applied:
                quoted_w = sum(
                    h.get("weight") or 0
                    for h, sym in zip(holdings, syms)
                    if sym and sym in quotes)
                ok, _reason = _overseas_estimate_ok(
                    coverage, quoted_w, f.get("report_date"))
                if not ok:
                    est_pct = None
            if est_pct is not None and not bond_applied and not is_mrf \
                    and coverage > 0:
                est_pct = _apply_beta(est_pct, betas.get(code))
        if est_pct is None:
            continue
        rows.append((code, minute_ts, round(est_pct, 2)))
    if rows:
        with db() as conn:
            conn.executemany(
                "INSERT INTO fund_minute_points(fund_code, ts, est_pct) "
                "VALUES(?,?,?) ON CONFLICT(fund_code, ts) DO UPDATE SET "
                "est_pct=excluded.est_pct", rows)
    _prune_fund_minute_points(now_cn.timestamp())
    _minute_point_last_ts = minute_ts
    return len(rows)


def _own_minute_points(codes: list, start_ts: int) -> dict:
    """{fund_code: [[ts, est_pct], ...]} own points since start_ts."""
    out = {c: [] for c in codes}
    if not codes:
        return out
    marks = ",".join("?" * len(codes))
    try:
        with db() as conn:
            rows = conn.execute(
                f"SELECT fund_code, ts, est_pct FROM fund_minute_points "
                f"WHERE fund_code IN ({marks}) AND ts>=? ORDER BY ts",
                (*codes, start_ts)).fetchall()
    except Exception:
        return out
    for r in rows:
        out[r["fund_code"]].append([r["ts"], r["est_pct"]])
    return out


_trends_rotation_cursor = 0   # next rotation slice index (mod slices)


def _rotation_market_active(market: Optional[str], now_cn: datetime) -> bool:
    """True while a market's minute trends can still move (session
    plus a post-close grace so the final points get captured).
    Rotating a closed market every rotation turn is pure white-hit
    load and, pre-open, is how full-day template rows got cached:
    the US-session window (21:00-05:00 Beijing) used to rotate every
    A/HK holding all night, and the CN window rotated US holdings
    all day. Their DB rows stay served stale_ok meanwhile; only the
    upstream refresh waits for the market. Unknown market: active
    (fail open)."""
    if not market:
        return True
    mins = now_cn.hour * 60 + now_cn.minute
    if market == "A":
        return _is_cn_trading_day(now_cn.date()) and 570 <= mins <= 990
    if market == "HK":
        return now_cn.weekday() < 5 and 570 <= mins <= 990
    if market == "US":
        now_et = now_cn.astimezone(ET_TZ)
        if not _is_us_trading_day(now_et.date()):
            return False
        emins = now_et.hour * 60 + now_et.minute
        return 570 <= emins <= _us_close_mins(now_et.date()) + 60
    spec = _MINUTE_POINT_SESSIONS.get(market)   # JP/KR/TW
    if spec:
        local = now_cn.astimezone(ZoneInfo(spec[0]))
        if local.weekday() >= 5:
            return False
        lmins = local.hour * 60 + local.minute
        return spec[1][0][0] - 15 <= lmins <= spec[1][-1][1] + 45
    return True


def _secid_market(secid: str) -> Optional[str]:
    """Market of a feeder-index / bond-proxy secid for rotation
    session filtering (None = unknown, stays in the pool)."""
    prefix = (secid or "").split(".", 1)[0]
    return {"0": "A", "1": "A", "2": "A", "116": "HK", "105": "US",
            "106": "US", "107": "US", "176": "JP", "177": "KR",
            "178": "TW"}.get(prefix)


async def _trends_warm_once(now: Optional[datetime] = None):
    """One trends-rotation tick (extracted for benchmarking/testing).

    Scope is every tracked fund (watchlist union holdings, all
    users): the pool is the deduped holding codes plus feeder
    tracking-index and bond-proxy secids, sorted for a stable
    stride, minus no-minute-data code classes (bonds/convertibles)
    and markets whose session is closed (their rows serve stale_ok;
    refreshing them is white-hit load and pre-open template risk).
    Each tick force-refreshes one strided 1/15 slice
    (pool[cursor::15]) through the existing gates (_trends_warm_sem
    4-wide, Tencent's own 4-wide semaphore + retry + breaker,
    per-secid failure backoff), so every secid is refreshed about
    every 15 minutes at a bounded rate -- roughly 53 requests per
    minute at ~780 holdings, never the all-at-once burst that got
    Tencent WAF-throttled on 2026-12-15. This replaces the old
    active-users-only warm: idle users' base curves stay fresh too,
    and the per-minute own points fill each fund's tail between
    rotation turns, so no page open waits on a trends fetch."""
    global _trends_rotation_cursor
    _maybe_prune_trends_cache()
    now_cn = now or datetime.now(CN_TZ)
    if not _in_trading_window(now_cn):
        # Outside any session (weekend/holiday/night gap): minute
        # trends can't move, so skip the whole upstream refresh; the
        # 900s off-window cadence still re-checks.
        _wstat("trends_warm", last_run=time.time(),
               last_result="outside trading window, skipped")
        return {"funds": 0, "secids": 0, "total_secids": 0,
                "skipped": True, "active_users": 0,
                "slice": _trends_rotation_cursor % _TRENDS_ROTATION_SLICES}
    rows = _tracked_funds()
    active_uids, _n_sessions = _active_uids()
    n = 0
    pool = []
    # Deduped by code: the same excluded holding appears in many
    # funds, and occurrence counting inflated the log (241 vs 149
    # unique on 2026-12-21) and misled the pool-size estimate.
    excluded_no_minute_codes = set()    # bond/convertible classes
    excluded_off_session_codes = set()  # market closed
    slice_idx = _trends_rotation_cursor % _TRENDS_ROTATION_SLICES
    if rows:
        date_str = now_cn.strftime("%Y-%m-%d")
        uniq = {}          # holding code -> (market map, name, market)
        feeder_codes = []
        for r, hold, mmap in await _warm_holdings_inputs(rows):
            for h in hold["holdings"]:
                if h["weight"] and h["code"] not in uniq:
                    if not _holding_has_minute_data(
                            h["code"], mmap, h.get("market")):
                        excluded_no_minute_codes.add(h["code"])
                        continue
                    if not _rotation_market_active(
                            _holding_market(h["code"], mmap,
                                            h.get("market")), now_cn):
                        excluded_off_session_codes.add(h["code"])
                        continue
                    uniq[h["code"]] = (mmap, h.get("name"), h.get("market"))
            if _is_feeder(r["fund_name"], hold["holdings"]):
                feeder_codes.append(r["fund_code"])
        # Pool entries: ("holding", code, mmap, name, market) for
        # stocks, ("secid", secid) for feeder indexes / bond proxies.
        pool = [("holding", c, m, nm, mk)
                for c, (m, nm, mk) in uniq.items()]
        secids = set(BOND_PROXY_SECIDS)
        for fc in feeder_codes:
            idx = await resolve_fund_index(fc)
            if idx and idx.get("secid"):
                secids.add(idx["secid"])
        # Feeder indexes / bond-proxy ETFs are never code-class
        # filtered (they are the minute-data source for their funds);
        # only the session filter applies, by secid market.
        active_secids = [secid for secid in secids
                         if _rotation_market_active(
                             _secid_market(secid), now_cn)]
        excluded_off_session_codes |= secids - set(active_secids)
        excluded_no_minute = len(excluded_no_minute_codes)
        excluded_off_session = len(excluded_off_session_codes)
        pool += [("secid", secid) for secid in active_secids]
        pool.sort(key=lambda e: (e[0], e[1]))
        chunk = pool[slice_idx::_TRENDS_ROTATION_SLICES]
        _trends_rotation_cursor += 1

        async def _warm_entry(entry):
            async with _trends_warm_sem:
                await asyncio.sleep(random.uniform(0, 0.3))
                if entry[0] == "holding":
                    _, code, mmap, name, market = entry
                    await fetch_holding_trends(
                        code, mmap, date_str, name, market, force=True)
                else:
                    async with _trends_sem:
                        await fetch_stock_trends(
                            entry[1], date_str, force=True)

        await asyncio.gather(*[_warm_entry(e) for e in chunk])
        n = len(chunk)
        _wstat("trends_warm", last_run=time.time(),
               last_result=(f"rotation slice {slice_idx + 1}/"
                            f"{_TRENDS_ROTATION_SLICES}: refreshed {n}/"
                            f"{len(pool)} secids for {len(rows)} funds "
                            f"(excluded {excluded_no_minute} no-minute, "
                            f"{excluded_off_session} off-session)"))
        print(f"[trends-warm] rotation slice {slice_idx + 1}/"
              f"{_TRENDS_ROTATION_SLICES}: refreshed {n}/{len(pool)} "
              f"secids for {len(rows)} funds "
              f"(excluded {excluded_no_minute} no-minute, "
              f"{excluded_off_session} off-session)", flush=True)
    else:
        _wstat("trends_warm", last_run=time.time(),
               last_result="no tracked funds")
    return {"funds": len(rows), "secids": n, "total_secids": len(pool),
            "skipped": False, "active_users": len(active_uids),
            "slice": slice_idx,
            "excluded_no_minute": excluded_no_minute,
            "excluded_off_session": excluded_off_session}


async def _trends_warm_loop():
    """Keep stock_trends_cache hot by rotation: one 1/15 slice of all
    tracked holdings per minute tick (see _trends_warm_once), so the
    base curve of every fund is at most ~15 minutes old and the own
    minute points fill the tail. The sleep is net of the slice's own
    duration, keeping the full cycle at ~15 minutes even when a slice
    takes most of its tick; a slice that overruns simply starts the
    next one sooner (concurrency gates still bound the rate).
    Startup is never blocked; errors are logged and skipped."""
    await asyncio.sleep(10 + random.uniform(0, 10))
    while True:
        started = time.time()
        try:
            await _trends_warm_once()
        except Exception as e:
            log_error("trends-warm", repr(e))
            _wstat("trends_warm", last_run=time.time(),
                   last_result=f"failed: {e!r}")
            print(f"[trends-warm] failed: {e!r}", flush=True)
        interval = _warm_interval()
        if _in_trading_window():
            interval = max(5.0, interval - (time.time() - started))
        _wstat("trends_warm", next_run=time.time() + interval)
        await asyncio.sleep(interval)


# ---------------------------------------------------------------- watchlist
# Pseudo-categories shown by the valuation-page submenu; never real rows.
RESERVED_CATEGORIES = ("全部", "未分组")


def category_order(conn, uid) -> list:
    return [r["name"] for r in conn.execute(
        "SELECT name FROM user_categories WHERE user_id=? ORDER BY sort_order, name", (uid,)
    ).fetchall()]


def holding_category_order(conn, uid) -> list:
    return [r["name"] for r in conn.execute(
        "SELECT name FROM user_holding_categories WHERE user_id=? ORDER BY sort_order, name", (uid,)
    ).fetchall()]


def sort_funds(rows, cat_order) -> list:
    """Order: named categories by category sort_order, uncategorized last,
    then fund sort_order, then id."""
    idx = {name: i for i, name in enumerate(cat_order)}

    def key(r):
        cat = r["category"] or ""
        if not cat:
            return (1, 0, r["sort_order"], r["id"])
        return (0, idx.get(cat, len(idx)), r["sort_order"], r["id"])

    return sorted(rows, key=key)


@app.get("/api/watchlist")
async def get_watchlist(session: Optional[str] = Cookie(default=None)):
    uid = current_user_id(session)
    with db() as conn:
        rows = conn.execute(
            "SELECT id, fund_code, fund_name, sort_order, category FROM user_funds WHERE user_id=? ORDER BY sort_order, id", (uid,)
        ).fetchall()
        cats = category_order(conn, uid)
    # Placeholder rows stored before the pingzhongdata second source
    # existed (e.g. 017437): offer them for a background resolve once.
    _schedule_placeholder_name_resolves(uid)
    return {"funds": [dict(r) for r in sort_funds(rows, cats)], "categories": cats}


# In-flight name resolves + last-failure times (item_id -> epoch). A
# placeholder row is only re-offered to upstream once per failure per
# 24h, so repeated list reads never hammer Eastmoney for a fund neither
# source knows.
_name_resolve_inflight: set[int] = set()
_name_resolve_failed_at: dict[int, float] = {}
_NAME_RESOLVE_RETRY_AFTER = 24 * 3600


async def _resolve_fund_name(item_id: int, code: str):
    """Fill in a placeholder fund name (inserted as the bare code) via the
    search API, in the background. Only replaces the placeholder, so a
    name supplied by the frontend is never overwritten. FundSearchAPI
    knows no 017437 (empty Datas); pingzhongdata does, so it is the
    second source."""
    if item_id in _name_resolve_inflight:
        return
    _name_resolve_inflight.add(item_id)
    resolved = False
    try:
        resp = await upstream_get(f"https://fundsuggest.eastmoney.com/FundSearch/api/FundSearchAPI.ashx?m=1&key={code}")
        name = next((d["NAME"] for d in resp.json().get("Datas", []) if d.get("CODE") == code and _is_fund_entry(d)), None)
        if not name:
            # Second source: pingzhongdata carries fS_name for funds the
            # search API misses (017437 华宝纳斯达克精选股票发起式(QDII)C).
            try:
                text = await fetch_pingzhong_text(code)
            except Exception:
                text = ""
            m = re.search(r"fS_name\s*=\s*[\"']([^\"']+)[\"']", text)
            if m:
                name = m.group(1).strip() or None
        if name:
            with db() as conn:
                cur = conn.execute(
                    "UPDATE user_funds SET fund_name=? WHERE id=? AND fund_name=?",
                    (name, item_id, code),
                )
            resolved = cur.rowcount > 0
    except Exception as e:
        print(f"[watchlist] name resolve failed for {code}: {e!r}", flush=True)
    finally:
        _name_resolve_inflight.discard(item_id)
        if resolved:
            _name_resolve_failed_at.pop(item_id, None)
        else:
            _name_resolve_failed_at[item_id] = time.time()


def _maybe_resolve_fund_name(item_id: int, code: str):
    """Schedule one background _resolve_fund_name unless one is already
    running for this row or a failed attempt is still inside its 24h
    cooldown."""
    if item_id in _name_resolve_inflight:
        return
    last = _name_resolve_failed_at.get(item_id)
    if last is not None and time.time() - last < _NAME_RESOLVE_RETRY_AFTER:
        return
    asyncio.create_task(_resolve_fund_name(item_id, code))


def _schedule_placeholder_name_resolves(uid):
    """One-shot backfill for rows stored as a bare-code placeholder
    (fund_name == fund_code): the next list read that sees one offers
    it to _resolve_fund_name in the background. A fixed row never
    matches again, so this runs at most once per row."""
    with db() as conn:
        rows = conn.execute(
            "SELECT id, fund_code FROM user_funds WHERE user_id=? AND fund_name=fund_code",
            (uid,),
        ).fetchall()
    for r in rows:
        _maybe_resolve_fund_name(r["id"], r["fund_code"])


async def _warm_fund_trends(code: str):
    """Warm holdings + minute trends for one newly added fund (mirrors
    _trends_warm_loop for a single fund) so its first curve is instant."""
    try:
        hold = await fetch_holdings(code)
        mmap = await fetch_stock_market_map(code)
        date_str = datetime.now(CN_TZ).strftime("%Y-%m-%d")
        await asyncio.gather(*[
            fetch_holding_trends(h["code"], mmap, date_str, h.get("name"), h.get("market"))
            for h in hold["holdings"] if h["weight"]])
    except Exception as e:
        print(f"[watchlist] trends warm failed for {code}: {e!r}", flush=True)


def _schedule_user_refresh(uid, warm_code=None):
    """After a watchlist mutation: invalidate the user's cached payloads
    and recompute them in the background (superseding any in-flight
    refresh) so the mutation itself returns immediately."""
    _est_gen[uid] = _est_gen.get(uid, 0) + 1
    _series_gen[uid] = _series_gen.get(uid, 0) + 1
    _est_cache.pop(uid, None)
    _series_cache.pop(uid, None)
    t = _est_tasks.get(uid)
    if t is not None and not t.done():
        t.cancel()
    _est_tasks[uid] = asyncio.create_task(_refresh_estimates(uid))
    t = _series_tasks.get(uid)
    if t is not None and not t.done():
        t.cancel()
    _series_tasks[uid] = asyncio.create_task(_refresh_series(uid))
    if warm_code:
        asyncio.create_task(_warm_fund_trends(warm_code))


@app.post("/api/watchlist")
async def add_watchlist(body: AddFundBody, session: Optional[str] = Cookie(default=None)):
    uid = current_user_id(session)
    code = body.fund_code.strip()
    if not FUND_CODE_RE.fullmatch(code):
        raise HTTPException(400, "基金代码需为 6 位数字")
    # Same semantics as set_category: strip, <=20 chars, "" = uncategorized,
    # named categories are auto-created if missing.
    category = (body.category or "").strip()
    if len(category) > 20:
        raise HTTPException(400, "分类名最多 20 个字符")
    if category in RESERVED_CATEGORIES:
        raise HTTPException(400, "该分类名已被系统占用")
    # Fast path: the frontend sends the name from its search result, so no
    # upstream call blocks the mutation. Without a name we insert the code
    # as a placeholder and resolve the real name in the background.
    name = (body.fund_name or "").strip()[:60] or code
    with db() as conn:
        try:
            cur = conn.execute(
                "INSERT INTO user_funds(user_id, fund_code, fund_name, sort_order, category, created_at) "
                "VALUES(?,?,?,(SELECT COALESCE(MAX(sort_order),-1)+1 FROM user_funds WHERE user_id=? AND category=?),?,?)",
                (uid, code, name, uid, category, category, now_iso()),
            )
            if category:
                conn.execute(
                    "INSERT OR IGNORE INTO user_categories(user_id, name, sort_order) VALUES(?,?,"
                    "(SELECT COALESCE(MAX(sort_order),-1)+1 FROM user_categories WHERE user_id=?))",
                    (uid, category, uid),
                )
        except sqlite3.IntegrityError:
            raise HTTPException(409, "该基金已在列表中")
    item_id = cur.lastrowid
    if name == code:
        _maybe_resolve_fund_name(item_id, code)
    _schedule_user_refresh(uid, warm_code=code)
    # Holder-count library (v1.5.0): a fund joining any watchlist joins
    # the in-library holder ranking; fetched in the background (7d cache).
    asyncio.create_task(_fetch_holders_bg(code))
    # No-blank-page rule: a fund the customer just added must be
    # prewarmed NOW, not after the 1/min queue drains — enqueue it at
    # priority 1 and start its full backfill in the background at once
    # (holdings/NAV/β/trends/holders), so the detail page opens with
    # data instead of an empty frame.
    with db() as conn:
        conn.execute(
            "INSERT INTO prewarm_queue(fund_code, status, priority, attempts, updated_at) "
            "VALUES(?,'pending',1,0,?) "
            "ON CONFLICT(fund_code) DO UPDATE SET priority=1",
            (code, time.time()))
    asyncio.create_task(_prewarm_one_guarded(code))
    return {"ok": True, "id": item_id, "fund_code": code, "fund_name": name, "category": category}


@app.delete("/api/watchlist/{item_id}")
async def delete_watchlist(item_id: int, session: Optional[str] = Cookie(default=None)):
    uid = current_user_id(session)
    with db() as conn:
        row = conn.execute(
            "SELECT fund_code FROM user_funds WHERE id=? AND user_id=?", (item_id, uid)
        ).fetchone()
        if row is None:
            raise HTTPException(404, "记录不存在")
        # Holdings and watchlist are independent (2026-12-01): deleting
        # a watched fund never touches holdings, and vice versa.
        cur = conn.execute("DELETE FROM user_funds WHERE id=? AND user_id=?", (item_id, uid))
    if cur.rowcount == 0:
        raise HTTPException(404, "记录不存在")
    _schedule_user_refresh(uid)
    return {"ok": True}


@app.post("/api/watchlist/reorder")
def reorder_watchlist(body: ReorderBody, session: Optional[str] = Cookie(default=None)):
    """Reorder funds within ONE category only; never affects category order."""
    uid = current_user_id(session)
    category = (body.category or "").strip()
    try:
        ids = [int(v) for v in body.ids]
    except (TypeError, ValueError):
        raise HTTPException(400, "基金列表不匹配，请刷新后重试")
    with db() as conn:
        existing = [r["id"] for r in conn.execute(
            "SELECT id FROM user_funds WHERE user_id=? AND category=?", (uid, category)
        ).fetchall()]
        if len(ids) != len(existing) or set(ids) != set(existing):
            raise HTTPException(400, "基金列表不匹配，请刷新后重试")
        updated = 0
        for pos, item_id in enumerate(ids):
            conn.execute(
                "UPDATE user_funds SET sort_order=? WHERE id=? AND user_id=? AND category=?",
                (pos, item_id, uid, category),
            )
            updated += 1
    _est_cache.pop(uid, None)  # fund order changed
    return {"ok": True, "updated": updated}


@app.post("/api/categories/reorder")
def reorder_categories(body: CategoryReorderBody, session: Optional[str] = Cookie(default=None)):
    """Reorder whole categories; funds move with their category."""
    uid = current_user_id(session)
    names = []
    for v in body.names:
        if not isinstance(v, str) or not v.strip():
            raise HTTPException(400, "分类名不能为空")
        names.append(v.strip())
    if len(names) != len(set(names)):
        raise HTTPException(400, "分类名不能重复")
    with db() as conn:
        existing = {r["name"] for r in conn.execute(
            "SELECT name FROM user_categories WHERE user_id=?", (uid,)).fetchall()}
        if set(names) != existing:
            raise HTTPException(400, "分类列表不匹配，请刷新后重试")
        updated = 0
        for pos, name in enumerate(names):
            cur = conn.execute(
                "UPDATE user_categories SET sort_order=? WHERE user_id=? AND name=?", (pos, uid, name)
            )
            updated += cur.rowcount
    _est_cache.pop(uid, None)  # category order changed
    return {"ok": True, "updated": updated}


@app.post("/api/categories")
def create_category(body: CategoryCreateBody, session: Optional[str] = Cookie(default=None)):
    uid = current_user_id(session)
    name = (body.name or "").strip()
    if not name or len(name) > 20:
        raise HTTPException(400, "分类名需 1-20 个字符")
    if name in RESERVED_CATEGORIES:
        raise HTTPException(400, "该分类名已被系统占用")
    with db() as conn:
        if conn.execute("SELECT 1 FROM user_categories WHERE user_id=? AND name=?", (uid, name)).fetchone():
            raise HTTPException(400, "分类已存在")
        conn.execute(
            "INSERT INTO user_categories(user_id, name, sort_order) VALUES(?,?,"
            "(SELECT COALESCE(MAX(sort_order),-1)+1 FROM user_categories WHERE user_id=?))",
            (uid, name, uid),
        )
    _est_cache.pop(uid, None)  # payload carries category list
    return {"ok": True, "name": name}


@app.post("/api/categories/rename")
def rename_category(body: CategoryRenameBody, session: Optional[str] = Cookie(default=None)):
    uid = current_user_id(session)
    old = (body.old or "").strip()
    new = (body.new or "").strip()
    if not new or len(new) > 20:
        raise HTTPException(400, "分类名需 1-20 个字符")
    if new in RESERVED_CATEGORIES:
        raise HTTPException(400, "该分类名已被系统占用")
    with db() as conn:
        if not conn.execute("SELECT 1 FROM user_categories WHERE user_id=? AND name=?", (uid, old)).fetchone():
            raise HTTPException(404, "分类不存在")
        if new != old and conn.execute("SELECT 1 FROM user_categories WHERE user_id=? AND name=?", (uid, new)).fetchone():
            raise HTTPException(400, "分类已存在")
        conn.execute("UPDATE user_categories SET name=? WHERE user_id=? AND name=?", (new, uid, old))
        conn.execute("UPDATE user_funds SET category=? WHERE user_id=? AND category=?", (new, uid, old))
    _est_cache.pop(uid, None)  # category renamed
    return {"ok": True, "name": new}


@app.post("/api/categories/delete")
def delete_category(body: CategoryDeleteBody, session: Optional[str] = Cookie(default=None)):
    uid = current_user_id(session)
    name = (body.name or "").strip()
    with db() as conn:
        if not conn.execute("SELECT 1 FROM user_categories WHERE user_id=? AND name=?", (uid, name)).fetchone():
            raise HTTPException(404, "分类不存在")
        conn.execute("UPDATE user_funds SET category='' WHERE user_id=? AND category=?", (uid, name))
        conn.execute("DELETE FROM user_categories WHERE user_id=? AND name=?", (uid, name))
    _est_cache.pop(uid, None)  # category deleted
    return {"ok": True}


@app.post("/api/watchlist/{item_id}/category")
def set_category(item_id: int, body: CategoryBody, session: Optional[str] = Cookie(default=None)):
    uid = current_user_id(session)
    category = (body.category or "").strip()
    if len(category) > 20:
        raise HTTPException(400, "分类名最多 20 个字符")
    if category in RESERVED_CATEGORIES:
        raise HTTPException(400, "该分类名已被系统占用")
    with db() as conn:
        cur = conn.execute(
            "UPDATE user_funds SET category=? WHERE id=? AND user_id=?", (category, item_id, uid)
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "记录不存在")
        if category:
            conn.execute(
                "INSERT OR IGNORE INTO user_categories(user_id, name, sort_order) VALUES(?,?,"
                "(SELECT COALESCE(MAX(sort_order),-1)+1 FROM user_categories WHERE user_id=?))",
                (uid, category, uid),
            )
        # Move fund to the end of its (new) category
        conn.execute(
            "UPDATE user_funds SET sort_order=(SELECT COALESCE(MAX(sort_order),-1)+1 FROM user_funds "
            "WHERE user_id=? AND category=? AND id<>?) WHERE id=? AND user_id=?",
            (uid, category, item_id, item_id, uid),
        )
    _est_cache.pop(uid, None)  # fund category changed
    return {"ok": True, "category": category}


# Per-user cache of the computed estimates payload: a full recompute
# fetches NAV + holdings + quotes for every fund and takes seconds, so
# page opens serve the cached payload instantly. Fresh (<30s) ->
# returned as-is; stale -> returned immediately at any age
# (stale-while-revalidate) while a deduped background task
# recomputes; no entry -> computed synchronously. The quote warmer
# also precomputes it every cycle, and the est warmer keeps
# recently-active users' payloads hot in trading hours, so even the
# first open after a server start hits the cache.
_est_cache = {}   # uid -> (computed_at_epoch, payload dict)
_est_tasks = {}   # uid -> asyncio.Task running _refresh_estimates
_est_gen = {}     # uid -> mutation counter; stale computes don't overwrite
_EST_TTL = 30
_EST_STALE_MAX = 60  # holdings reads kick a background refresh past this age
_EST_MAX_AGE = 600  # past this age a served payload is flagged _stale_cache (昨日缓存)


async def _compute_estimates(uid):
    with db() as conn:
        rows = conn.execute(
            "SELECT id, fund_code, fund_name, category, sort_order FROM user_funds WHERE user_id=? ORDER BY sort_order, id", (uid,)
        ).fetchall()
        cats = category_order(conn, uid)
        urow = conn.execute("SELECT refresh_seconds FROM users WHERE id=?", (uid,)).fetchone()
        refresh_seconds = urow["refresh_seconds"] if urow else 60
    rows = sort_funds(rows, cats)
    # Fetch NAV + holdings per fund in parallel, collect all symbols,
    # then one batch quote call.
    async def _fund_inputs(r):
        # Per-fund fault tolerance: one fund with no reachable NAV source
        # (e.g. HK MRF 968061 — lsjz returns an empty list) must not 502
        # the whole page; it renders with empty NAV fields instead.
        try:
            nav = await _singleflight(
                f"nav:{r['fund_code']}:{r['fund_name']}",
                lambda r=r: fetch_nav(r["fund_code"], r["fund_name"]))
        except Exception:
            nav = {"nav_date": None, "dwjz": None, "jzzzl": None,
                   "prev_nav_date": None, "prev_dwjz": None, "prev_jzzzl": None,
                   "stale": True}
        try:
            hold = await _singleflight(
                f"hold:{r['fund_code']}",
                lambda r=r: fetch_holdings(r["fund_code"]))
        except Exception:
            hold = {"holdings": [], "report_label": None, "report_date": None, "stale": True}
        mmap = await _singleflight(
            f"mmap:{r['fund_code']}",
            lambda r=r: fetch_stock_market_map(r["fund_code"]))
        syms = [await holding_quote_symbol(h, mmap) for h in hold["holdings"]]
        try:
            stock_position = await _singleflight(
                f"spos:{r['fund_code']}",
                lambda r=r: fetch_stock_position(r["fund_code"]))
        except Exception:
            stock_position = None
        return (r, nav, hold, syms, stock_position)

    per_fund = await asyncio.gather(*[_fund_inputs(r) for r in rows])
    all_symbols = [s for (_, _, _, syms, _) in per_fund for s in syms if s]
    # Bond funds (no stock holdings) are estimated from a bond-ETF
    # proxy (see _bond_proxy_for); always fetch every proxy quote.
    all_symbols.extend(BOND_PROXY_SYMBOLS)
    # Feeder funds: tracking-index symbols join the same batch so the
    # card estimate is quote-fresh (same source as the recorder's
    # feeder minute point and the curve final point), instead of
    # waiting on the trends rotation.
    feeder_idx_by_code = {}
    feeder_cands = [r["fund_code"] for r, _nav, hold, _syms, _sp in per_fund
                    if sum(h["weight"] for h in hold["holdings"]) == 0
                    and _is_feeder(r["fund_name"], hold["holdings"])]
    if feeder_cands:
        got = await asyncio.gather(
            *[resolve_fund_index(c) for c in feeder_cands],
            return_exceptions=True)
        feeder_idx_by_code = {
            c: (v if isinstance(v, dict) else None)
            for c, v in zip(feeder_cands, got)}
        for idx in feeder_idx_by_code.values():
            isym = _index_quote_symbol(idx.get("secid")) if idx else None
            if isym:
                all_symbols.append(isym)
    quotes = await fetch_quotes(all_symbols)
    q_stale = quotes_stale()
    # Industries/sectors for the union of holding codes (A-share via F10,
    # DB-cached 30d; overseas via manual table; failures yield no sector).
    ind_codes = sorted({h["code"] for (_, _, hold, _, _) in per_fund
                        for h in hold["holdings"] if h["code"]})
    ind_results = await asyncio.gather(
        *[_singleflight(f"ind:{c}", lambda c=c: fetch_industry(c))
          for c in ind_codes], return_exceptions=True)
    industries = {c: (v if isinstance(v, str) else None)
                  for c, v in zip(ind_codes, ind_results)}
    # 细主题归属（2026-12-16）：持仓股主主题（DB 映射，后台回填维护，
    # 请求路径不抓 F10）-> 每基金前二主题 + 主题指数涨跌。无映射/占比
    # 太低的基金 display 为空，下方回退现有粗行业，不空白。
    with db() as conn:
        _main_themes = _stock_main_themes(conn, ind_codes)
    _fund_display = {}
    _fund_weights = {}
    for r, _nav, hold, _syms, _sp in per_fund:
        _w = _fund_theme_weights(hold["holdings"], _main_themes)
        _fund_weights[r["fund_code"]] = _w
        _fund_display[r["fund_code"]] = _sector_display_themes(_w)
    _need_bk = sorted({_SECTOR_THEME_BY_ID[tid][2]
                       for disp in _fund_display.values() for tid, _ in disp})
    _bk_results = await asyncio.gather(
        *[_fetch_bk_index(bk) for bk in _need_bk], return_exceptions=True)
    _bk_by_code = {bk: (v if isinstance(v, dict) else None)
                   for bk, v in zip(_need_bk, _bk_results)}
    # TrueNAV 1.3: top-3 theme norm change per fund for the residual
    # half-blend (bk cache just warmed by the display fetch above).
    _theme_change = await _theme_blend_changes(
        {fc: w[:3] for fc, w in _fund_weights.items()})
    # 顺手刷新这些基金的 fund_theme（前三主题），总览基金数保持新鲜。
    try:
        _now_ts = time.time()
        with db() as conn:
            for _fc, _w in _fund_weights.items():
                if not _w:
                    continue
                conn.execute("DELETE FROM fund_theme WHERE fund_code=?", (_fc,))
                for _rank, (_tid, _wt) in enumerate(_w[:3], 1):
                    conn.execute(
                        "INSERT OR REPLACE INTO fund_theme"
                        "(fund_code, theme_id, weight_pct, rank, updated_at) "
                        "VALUES(?,?,?,?,?)",
                        (_fc, _tid, round(_wt, 2), _rank, _now_ts))
    except Exception:
        pass
    # Fund types (QDII detection for NAV publish timing; bond/money funds
    # have no stock holdings to estimate from). DB-cached 30d.
    type_results = await asyncio.gather(
        *[_singleflight(f"ftype:{r['fund_code']}",
                        lambda r=r: fetch_fund_type(r["fund_code"]))
          for r in rows], return_exceptions=True)
    fund_types = {r["fund_code"]: (v if isinstance(v, str) else None)
                  for r, v in zip(rows, type_results)}
    out = []
    for r, nav, hold, syms, stock_position in per_fund:
        est_pct, est_pct_ext, coverage, quote_time, skipped = 0.0, 0.0, 0.0, None, []
        has_us, has_ext = False, False
        quoted_w_ext, wchg_ext = 0.0, 0.0
        detail = []
        for h, sym in zip(hold["holdings"], syms):
            coverage += h["weight"]
            q = quotes.get(sym) if sym else None
            if q:
                # Extended-hours estimate: US holdings use ext change when
                # valid (else their regular change); others same as main.
                chg_ext = q.get("change_pct_ext")
                if sym and sym.startswith("gb_"):
                    has_us = True
                    if chg_ext is not None:
                        has_ext = True
                    chg_used = chg_ext if chg_ext is not None else q["change_pct"]
                else:
                    chg_used = q["change_pct"]
                est_pct_ext += h["weight"] * chg_used / 100
                quoted_w_ext += h["weight"]
                wchg_ext += h["weight"] * chg_used
                qt = q["quote_time"]
                if qt and (quote_time is None or qt.replace("/", "-") > quote_time.replace("/", "-")):
                    quote_time = qt
                detail.append({**h, "change_pct": round(q["change_pct"], 2),
                               "change_pct_ext": round(chg_ext, 2) if chg_ext is not None else None})
            else:
                skipped.append(h["code"])
                detail.append({**h, "change_pct": None, "change_pct_ext": None})
        # P0 residual fill for the ext estimate too: undisclosed stock
        # weight moves at the disclosed holdings' ext weighted average.
        residual = _residual_pct(coverage, stock_position)
        if residual > 0 and quoted_w_ext > 0:
            est_pct_ext += residual * (wchg_ext / quoted_w_ext) / 100
        # Main estimate: same helper the history endpoint uses for its
        # final curve point (same quotes, same formula).
        est_pct, _ = _live_est_pct(
            hold["holdings"], syms, quotes, stock_position,
            theme_change=_theme_change.get(r["fund_code"]))
        # US holiday: a fund whose holdings are all US has no session
        # today — no estimate is computed at all (same as CN pre-open
        # below: the raw 0.00% plus beta alpha would invent a fake move,
        # e.g. -0.02%); the flag lets the frontend show 休市 / 休市无估值
        # and hide today's curve. US quotes are already forced to 0.00%
        # in us_quote_with_ext, so mixed funds still estimate normally
        # from their non-US sleeve.
        today_et = datetime.now(ET_TZ).date()
        us_holiday = _us_holiday_fund(datetime.now(ET_TZ),
                                      hold["holdings"])
        # CN pre-open: weekday before 09:30 with no US holdings — nothing
        # in the fund's markets has traded today yet. Same predicate the
        # curve already uses (_preopen_no_us), so card and curve agree:
        # no estimate at all, instead of a beta-shifted 0.00%.
        cn_preopen = _preopen_no_us(datetime.now(CN_TZ), hold["holdings"])
        # CN non-trading day (weekend / holiday), no US holdings: the
        # A/HK quotes are Friday's replay — no estimate (see _cn_closed_no_us).
        cn_closed = _cn_closed_no_us(datetime.now(CN_TZ), hold["holdings"])
        # ETF feeder funds have no usable stock holdings (est would be a
        # meaningless 0.00%): use the tracking index's latest change.
        feeder_applied = False
        if coverage == 0 and _is_feeder(r["fund_name"], hold["holdings"]):
            idx = feeder_idx_by_code.get(r["fund_code"])
            us_idx_holiday = (idx and idx.get("secid")
                              and idx["secid"].split(".", 1)[0] in ("105", "106", "107")
                              and today_et in US_HOLIDAYS)
            if idx and idx.get("secid") and not us_idx_holiday:
                isym = _index_quote_symbol(idx["secid"])
                iq = quotes.get(isym) if isym else None
                if iq and iq.get("change_pct") is not None:
                    chg, feeder_quote_time = iq["change_pct"], \
                        iq.get("quote_time")
                else:
                    async with _trends_sem:
                        tr = await fetch_stock_trends(
                            idx["secid"],
                            datetime.now(CN_TZ).strftime("%Y-%m-%d"))
                    chg = _index_latest_chg(tr)
                    feeder_quote_time = (
                        datetime.fromtimestamp(tr["points"][-1][0], CN_TZ)
                        .strftime("%Y-%m-%d %H:%M")
                        if chg is not None else None)
                if chg is not None:
                    feeder_applied = True
                    est_pct = chg
                    coverage = 100.0
                    detail = [{"code": idx["secid"].split(".", 1)[1],
                               "name": idx["index_name"], "weight": 100.0,
                               "change_pct": round(chg, 2), "change_pct_ext": None}]
                    skipped = []
                    quote_time = feeder_quote_time
        # Bond funds disclose no stock holdings: estimate from a bond-ETF
        # proxy chosen by subtype (see _bond_proxy_for), like other apps'
        # bond-index estimates. Money-market funds stay NAV-only (different semantics).
        bond_applied = False
        bond_row = None
        ftype0 = fund_types.get(r["fund_code"]) or ""
        bond_proxy = BOND_PROXY_DEFAULT
        bond_got = None
        if not feeder_applied and _is_bond_proxy_ftype(ftype0):
            _bname, _bbench, _bhold = _bond_context(r["fund_code"],
                                                    r["fund_name"])
            bond_row = _bond_beta_row(r["fund_code"])
            bond_got = _bond_proxy_estimate(
                _quoted_weight(hold["holdings"], syms, quotes), ftype0,
                quotes, _bname, _bbench, bond_row,
                holdings=hold["holdings"] or _bhold)
        if bond_got is not None:
            bond_proxy, bond_est, bond_raw = bond_got
            bond_applied = True
            est_pct = bond_est
            detail = [{"code": bond_proxy[1][2:], "name": bond_proxy[2], "weight": 100.0,
                       "change_pct": round(bond_raw, 2), "change_pct_ext": None}]
            skipped = []
            quote_time = quotes[bond_proxy[1]]["quote_time"]
        # Main sector: group top-10 holdings by industry/sector, take the
        # largest summed weight; sector change = weighted change of that
        # sector's own holdings (same quotes as the estimate). share_pct
        # is absolute (% of fund NAV, same basis as the holding weights),
        # not normalized by coverage. Computed from the raw holdings so
        # feeder funds (zero weights) get null.
        sector = None
        sec_w: dict = {}
        sec_num: dict = {}
        sec_den: dict = {}
        for h, sym in zip(hold["holdings"], syms):
            ind = industries.get(h["code"])
            if not ind or not h["weight"]:
                continue
            sec_w[ind] = sec_w.get(ind, 0.0) + h["weight"]
            q = quotes.get(sym) if sym else None
            if q:
                sec_num[ind] = sec_num.get(ind, 0.0) + h["weight"] * q["change_pct"]
                sec_den[ind] = sec_den.get(ind, 0.0) + h["weight"]
        raw_coverage = sum(h["weight"] for h in hold["holdings"])
        if sec_w and raw_coverage > 0:
            main_ind = max(sec_w, key=sec_w.get)
            sector = {
                "name": _short_industry(main_ind),
                "share_pct": round(sec_w[main_ind], 1),
                "change_pct": round(sec_num[main_ind] / sec_den[main_ind], 2)
                if sec_den.get(main_ind) else None,
            }
        elif raw_coverage > 0 and FUYAO_ENABLED:
            # No per-stock industry resolved at all (F10 down / unknown
            # codes) -> fund-level fuyao industry allocation (v1.4.8).
            # Display only: name + disclosed ratio, no live change.
            sector = await fetch_industry_allocation_fuyao(r["fund_code"])
        # CN-closed day: the sector change is Friday's replay too —
        # keep the name/share (disclosed allocation), drop the move.
        if cn_closed and sector:
            sector = {**sector, "change_pct": None}
        # 细主题优先于粗行业：双主题展示（前二），涨跌为主题指数当日
        # 涨跌；休市/盘前指数非今日则只留名称+占比（与粗行业同口径）。
        _disp = _fund_display.get(r["fund_code"]) or []
        if _disp:
            _themes = []
            for _tid, _wt in _disp:
                _meta = _SECTOR_THEME_BY_ID[_tid]
                _idx = _bk_by_code.get(_meta[2])
                _chg = (_idx["change_pct"] if _idx and _idx["is_today"]
                        and not cn_closed else None)
                _themes.append({"theme_id": _tid, "name": _meta[1],
                                "share_pct": round(_wt, 1),
                                "change_pct": _chg, "bk_code": _meta[2],
                                "kind": _meta[3]})
            sector = {"name": _themes[0]["name"],
                      "share_pct": _themes[0]["share_pct"],
                      "change_pct": _themes[0]["change_pct"],
                      "themes": _themes, "source": "theme"}
        # Pre-open / US holiday / CN-closed day: drop the estimate
        # entirely — the feeder/bond overrides above are pre-open quotes
        # too (previous close, 0.00%), and the beta calibration below
        # would turn that 0.00% into a fake -0.02%.
        if cn_preopen or us_holiday or cn_closed:
            est_pct = None
        # QDII overseas fallback (TrueNAV 1.2 QDII 适配): an estimate
        # built on overseas-archive holdings is published only when
        # the quality gate passes — enough of the disclosed weight with
        # live quotes and a fresh-enough report. Otherwise the card
        # shows the official NAV only (est None), never a partial
        # number dressed up as a whole-fund move. quoted_w_ext counts
        # every holding with a quote row (ext or regular).
        degraded_reason = None
        if est_pct is not None and hold.get("source") == "overseas" \
                and not feeder_applied and not bond_applied:
            ok, degraded_reason = _overseas_estimate_ok(
                coverage, quoted_w_ext, hold.get("report_date"))
            if not ok:
                est_pct = None
        est_nav = nav["dwjz"] * (1 + est_pct / 100) if (nav["dwjz"] and est_pct is not None) else None
        # Ext estimate only when the fund holds US stocks with valid ext data
        # (change_pct_ext is None during US regular hours -> null then too).
        show_ext = has_us and has_ext and degraded_reason is None
        est_nav_ext = nav["dwjz"] * (1 + est_pct_ext / 100) if (show_ext and nav["dwjz"]) else None
        ftype = fund_types.get(r["fund_code"])
        # QDII funds publish NAV T-1; domestic funds (incl. A+H via 港股通)
        # publish same-day. Judge by fund type, not by holdings' markets.
        is_qdii = bool(ftype and "QDII" in ftype) or "QDII" in (r["fund_name"] or "")
        # Hong Kong MRF funds （互认基金） publish NAV T+1 or later, like QDII.
        is_mrf = ftype == "香港互认基金" or r["fund_code"][:3] in ("968", "969")
        # Bond/money funds disclose no stock holdings: no estimate, no
        # curve, and no stale warning (their empty holdings page is not
        # "stale data"). Feeder-index and bond-ETF-estimated funds excluded.
        no_stock_holdings = coverage == 0 and not feeder_applied and not bond_applied
        # Cold fund (just added, holdings+NAV both still warming): not a
        # bond/money no-estimate fund and not "closed" — the frontend
        # paints 更新中 and suppresses the curve until data lands.
        warming = (no_stock_holdings and nav["dwjz"] is None and not is_mrf
                   and "货币" not in (ftype or "")
                   and not _is_bond_proxy_ftype(ftype or ""))
        if warming:
            est_pct = None
        # P1 β calibration: correct the holdings-based estimate with the
        # fund's historical α/β (60d regression vs official NAV changes).
        # Feeder/bond estimates have their own anchors and MRF funds have
        # no holdings estimate — none of those are calibrated. The ext
        # (pre/post-market) estimate stays raw by design.
        beta_row = _beta_row(r["fund_code"])
        _ensure_beta(r["fund_code"])
        beta_applied = False
        if est_pct is not None and not feeder_applied and not bond_applied and not no_stock_holdings and not is_mrf:
            cal = _apply_beta(est_pct, beta_row)
            if cal != est_pct:
                beta_applied = True
                est_pct = cal
                est_nav = nav["dwjz"] * (1 + est_pct / 100) if nav["dwjz"] else None
        # Re-anchor once in the backend (QDII narrow window): card and
        # holdings page share est_nav/est_nav_ext, so neither double-
        # counts last night's US move after the NAV publishes.
        est_nav, est_nav_ext = _anchored_est_navs(
            nav, est_pct, est_pct_ext, show_ext,
            is_qdii=is_qdii, is_mrf=is_mrf, holdings=hold["holdings"],
            us_holiday=us_holiday, cn_closed=cn_closed)
        out.append({
            "id": r["id"], "fund_code": r["fund_code"], "fund_name": r["fund_name"], "category": r["category"] or "",
            "fund_type": ftype, "is_qdii": is_qdii, "is_mrf": is_mrf,
            "bond_est": bond_applied,
            "no_stock_holdings": no_stock_holdings and not warming,
            "warming": warming,
            "bond_proxy_name": bond_proxy[2] if bond_applied else None,
            "us_holiday": us_holiday,
            "cn_preopen": cn_preopen,
            "cn_closed": cn_closed,
            "nav_date": nav["nav_date"], "dwjz": nav["dwjz"], "jzzzl": nav["jzzzl"],
            "prev_nav_date": nav.get("prev_nav_date"), "prev_dwjz": nav.get("prev_dwjz"), "prev_jzzzl": nav.get("prev_jzzzl"),
            "est_nav": round(est_nav, 4) if est_nav else None,
            "est_change_pct": round(est_pct, 2) if est_pct is not None else None,
            "credibility": (_bond_credibility(bond_row) if bond_applied
                            else _credibility(beta_row) if not (
                                feeder_applied or no_stock_holdings
                                or is_mrf) else None),
            "beta": (round(bond_row["beta"], 3) if (
                        bond_applied and est_pct is not None
                        and _bond_beta_matches(bond_row, bond_proxy[1][2:]))
                     else round(beta_row["beta"], 3) if (
                        beta_applied and beta_row
                        and beta_row.get("beta") is not None) else None),
            "est_nav_ext": round(est_nav_ext, 4) if est_nav_ext else None,
            "est_change_pct_ext": round(est_pct_ext, 2) if show_ext else None,
            "coverage_pct": round(coverage, 2),
            "stock_position_pct": round(stock_position, 2) if stock_position is not None else None,
            "residual_pct": round(_residual_pct(raw_coverage, stock_position), 2),
            "report_label": hold["report_label"], "report_date": hold["report_date"],
            "holdings_source": hold.get("source"),
            "degraded_reason": degraded_reason,
            "quote_time": quote_time,
            "stale": False if no_stock_holdings else (nav["stale"] or hold["stale"] or q_stale),
            "skipped_holdings": skipped, "holdings": detail,
            "sector": sector,
        })
    return {"funds": out, "categories": cats, "refresh_seconds": refresh_seconds, "version": APP_VERSION, "disclaimer": "自算估值，仅供参考，以基金公司公布净值为准"}


async def _refresh_estimates(uid):
    gen = _est_gen.get(uid, 0)
    try:
        payload = await _compute_estimates(uid)
        if _est_gen.get(uid, 0) == gen:  # not superseded by a mutation
            _cache_put(_est_cache, uid, (time.time(), payload), 256)
    except Exception as e:
        print(f"[estimates] background refresh failed for uid {uid}: {e!r}")
    finally:
        if _est_tasks.get(uid) is asyncio.current_task():
            _est_tasks.pop(uid, None)


async def _await_refresh(tasks: dict, uid):
    """Wait for an in-flight background refresh (following superseding
    tasks) so a cache-miss request reuses it instead of duplicating the
    compute. Re-raises only if this request itself is cancelled."""
    while True:
        t = tasks.get(uid)
        if t is None or t.done():
            return
        try:
            await asyncio.shield(t)
            return
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            continue  # superseded by a newer refresh; wait for that one
        except Exception:
            return


# ---------------------------------------------------------------- holdings (Phase 1, 2026-11-30)
# One row per buy in user_holdings; shares/cost_amount are Decimal
# strings. Valuation only reads already-cached data: the per-user
# TrueNAV payload in _est_cache and the official-NAV rows in nav_cache.
# Nothing here calls fetch_nav/_compute_estimates, so a holdings read
# can never trigger a cold TrueNAV compute.


def _parse_holding_decimal(raw, field: str) -> Decimal:
    """Strict Decimal parse for holdings money/shares input."""
    try:
        val = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError, AttributeError):
        raise HTTPException(400, f"{field}格式错误")
    if not val.is_finite():
        raise HTTPException(400, f"{field}格式错误")
    return val


def _check_holding_shares(raw) -> str:
    val = _parse_holding_decimal(raw, "份额")
    if val <= 0:
        raise HTTPException(400, "份额必须大于 0")
    if -val.as_tuple().exponent > 4:
        raise HTTPException(400, "份额最多 4 位小数")
    return str(val)


def _check_holding_cost(raw) -> str:
    val = _parse_holding_decimal(raw, "成本金额")
    if val <= 0:
        raise HTTPException(400, "成本金额必须大于 0")
    return str(val)


def _check_holding_amount(raw) -> Decimal:
    val = _parse_holding_decimal(raw, "持有金额")
    if val <= 0:
        raise HTTPException(400, "持有金额必须大于 0")
    return val


def _check_holding_profit(raw) -> Decimal:
    return _parse_holding_decimal(raw, "持有收益")


def _check_holding_days(raw) -> int:
    try:
        days = int(str(raw).strip())
    except (ValueError, AttributeError):
        raise HTTPException(400, "持有时间需为整数天数")
    if days < 0 or days > 36500:
        raise HTTPException(400, "持有时间需为 0–36500 天")
    return days


def _holding_entry_nav(code):
    """(nav, nav_type) for amount/profit entry conversion, cache only.

    Only the latest official (confirmed) NAV from nav_cache. The
    editable holding profit is anchored to the confirmed NAV: today's
    TrueNAV estimate is never used here, so an edit can never bake
    the day's estimated move into shares / cost. Returns (None, None)
    when the fund has no confirmed NAV yet. Never touches the network,
    so an entry can never trigger a cold TrueNAV compute.
    """
    with db() as conn:
        row = conn.execute(
            "SELECT dwjz FROM nav_cache WHERE fund_code=?", (code,)).fetchone()
    if row and row["dwjz"]:
        return Decimal(str(row["dwjz"])), "official"
    return None, None


def _holding_official_nav_map(codes):
    """{code: (nav, nav_date)} latest official NAV from nav_cache only.

    The confirmed-NAV view of a holding (edit prefill): confirmed
    amount = shares x official NAV, confirmed profit = confirmed
    amount - cost. Never touches the network.
    """
    out = {}
    if not codes:
        return out
    with db() as conn:
        q = ("SELECT fund_code, nav_date, dwjz FROM nav_cache "
             "WHERE fund_code IN (%s)" % ",".join("?" * len(codes)))
        for r in conn.execute(q, tuple(codes)).fetchall():
            if r["dwjz"]:
                out[r["fund_code"]] = (Decimal(str(r["dwjz"])), r["nav_date"])
    return out


def _dec_str(d: Decimal) -> str:
    """Plain decimal string without trailing zeros or exponent."""
    s = format(d, "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


def _holding_convert(amount, profit, days, nav, today):
    """(shares, cost, buy_date) from amount/profit/days at a NAV.

    shares = amount / NAV (4dp, half-up); cost = amount - profit;
    buy_date = today - days, so holding days grow automatically.
    """
    shares = (amount / nav).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    cost = amount - profit
    return _dec_str(shares), _dec_str(cost), (today - timedelta(days=days)).isoformat()


def _holding_nav_map(uid, codes, now: Optional[datetime] = None):
    """{code: (nav, nav_type, nav_date, prev_dwjz)} from cache only.

    Precedence on a CN trading day: today's published official NAV
    wins; otherwise today's TrueNAV estimate from the user's cached
    estimates payload (this covers the post-close window until the
    official NAV is published, and it is marked as an estimate);
    otherwise the latest official NAV. Non-trading days always use
    the latest official NAV. A fund with neither is (None, None, None,
    prev) and renders as 估值暂不可用. Never touches the network.
    The 4th element is the day-P&L anchor: for the estimate branch it
    is the latest official NAV (today's move is measured off
    yesterday's confirmed close); for today's published official NAV
    it is prev_dwjz (today's published move); for the fallback to the
    latest official NAV it is that NAV itself, so the day P&L is 0 --
    with no today's estimate and nothing published today there is no
    known move for today, and anchoring to prev_dwjz would replay
    yesterday's move as today's (2026-12-04: pre-open showed -261.93
    for 006810). A fund with no prev NAV at all keeps None, so its day
    P&L stays uncomputable instead of 0.
    """
    now = now or datetime.now(CN_TZ)
    today = now.date()
    trading = _is_cn_trading_day(today)
    hit = _est_cache.get(uid)
    est_today = (hit is not None
                 and datetime.fromtimestamp(hit[0], CN_TZ).date() == today)
    est_by_code = {}
    if hit is not None:
        for f in (hit[1].get("funds") or []):
            est_by_code[f["fund_code"]] = f
    nav_rows = {}
    if codes:
        with db() as conn:
            q = "SELECT fund_code, nav_date, dwjz, prev_nav_date, prev_dwjz FROM nav_cache WHERE fund_code IN (%s)" % ",".join("?" * len(codes))
            for r in conn.execute(q, tuple(codes)).fetchall():
                nav_rows[r["fund_code"]] = r
    out = {}
    for code in codes:
        est = est_by_code.get(code)
        row = nav_rows.get(code)
        prev = row["prev_dwjz"] if row else (est.get("prev_dwjz") if est else None)
        if row and row["dwjz"] and row["nav_date"] == today.isoformat():
            out[code] = (Decimal(str(row["dwjz"])), "official", row["nav_date"], prev)
        elif trading and est_today and est and est.get("est_nav"):
            # Day P&L anchors to the latest official NAV: the estimate
            # is today's move off yesterday's confirmed close, not off
            # the day before -- prev_dwjz would skip a day.
            est_prev = row["dwjz"] if (row and row["dwjz"]) else prev
            out[code] = (Decimal(str(est["est_nav"])), "estimate", est.get("nav_date"), est_prev)
        elif row and row["dwjz"]:
            # No today's estimate and no official NAV published today:
            # no known move for today, so the day P&L anchors to the
            # latest official NAV itself (day = 0). Anchoring to
            # prev_dwjz would replay yesterday's move as today's.
            # prev None (first NAV ever) stays None: day uncomputable.
            nav = Decimal(str(row["dwjz"]))
            out[code] = (nav, "official", row["nav_date"],
                         nav if prev is not None else None)
        else:
            out[code] = (None, None, None, prev)
    return out


def _backfill_pending_shares(uid):
    """Fill shares for pending rows whose fund now has a confirmed NAV.

    shares = pending_amount / official NAV, same 4dp half-up rule as
    _holding_convert; then clear the pending marker and amount. Rows
    whose fund still has no official NAV stay pending, and a rounding
    to zero shares (tiny amount vs huge NAV) also stays pending rather
    than storing a zero share count. Only official NAV counts here —
    a TrueNAV estimate never backfills shares.
    """
    with db() as conn:
        rows = conn.execute(
            "SELECT id, fund_code, pending_amount FROM user_holdings "
            "WHERE user_id=? AND shares_pending=1", (uid,)).fetchall()
    if not rows:
        return 0
    official_map = _holding_official_nav_map([r["fund_code"] for r in rows])
    filled = 0
    with db() as conn:
        for r in rows:
            entry = official_map.get(r["fund_code"])
            if not entry:
                continue
            nav, _nav_date = entry
            shares = (Decimal(r["pending_amount"]) / nav).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP)
            if shares <= 0:
                continue
            conn.execute(
                "UPDATE user_holdings SET shares=?, shares_pending=0, "
                "pending_amount=NULL, updated_at=? WHERE id=? AND user_id=?",
                (_dec_str(shares), now_iso(), r["id"], uid))
            filled += 1
    return filled


def _holding_money(val: Optional[Decimal]):
    """Decimal -> 2dp float for JSON; None stays None."""
    return round(float(val), 2) if val is not None else None


def _migrate_holding_categories(uid):
    """One-time lazy copy of watchlist categories into the holdings
    namespace (2026-12-01: holdings categories split from watchlist
    categories). Runs on the first GET /api/holdings after the split:
    every holding fund copies its current watchlist category (a fund
    not watched stays ungrouped), creating the name in
    user_holding_categories when needed. Idempotent: a per-user marker
    row records that the copy ran, so a later GET never touches
    categories again -- a category the user set by hand afterwards
    (including back to ungrouped) is never overwritten. Setting a
    fund's holdings category via the API also writes the marker, so a
    hand-set category made before the first GET is safe too. Returns
    how many funds were copied (0 when already migrated).
    """
    with db() as conn:
        if conn.execute("SELECT 1 FROM user_holding_cat_migrated WHERE user_id=?", (uid,)).fetchone():
            return 0
        funds = [r["fund_code"] for r in conn.execute(
            "SELECT DISTINCT fund_code FROM user_holdings WHERE user_id=?", (uid,)).fetchall()]
        watch = {r["fund_code"]: (r["category"] or "") for r in conn.execute(
            "SELECT fund_code, category FROM user_funds WHERE user_id=?", (uid,)).fetchall()}
        for code in funds:
            cat = watch.get(code, "")
            if cat:
                conn.execute(
                    "INSERT OR IGNORE INTO user_holding_categories(user_id, name, sort_order) VALUES(?,?,"
                    "(SELECT COALESCE(MAX(sort_order),-1)+1 FROM user_holding_categories WHERE user_id=?))",
                    (uid, cat, uid))
            conn.execute(
                "INSERT INTO user_holding_prefs(user_id, fund_code, dividend_mode, category, updated_at) "
                "VALUES(?,?, 'reinvest', ?, ?) ON CONFLICT(user_id, fund_code) DO UPDATE SET "
                "category=excluded.category, updated_at=excluded.updated_at",
                (uid, code, cat, now_iso()))
        conn.execute("INSERT OR IGNORE INTO user_holding_cat_migrated(user_id, migrated_at) VALUES(?,?)",
                     (uid, now_iso()))
    return len(funds)


def _holdings_grouped(uid):
    """(rows grouped per fund, watchlist meta, holdings category order)."""
    with db() as conn:
        rows = conn.execute(
            "SELECT id, fund_code, buy_date, shares, cost_amount, shares_pending, pending_amount, created_at, updated_at "
            "FROM user_holdings WHERE user_id=? ORDER BY buy_date, id", (uid,)).fetchall()
        meta = {r["fund_code"]: r for r in conn.execute(
            "SELECT fund_code, fund_name, category FROM user_funds WHERE user_id=?", (uid,)).fetchall()}
        cats = holding_category_order(conn, uid)
    by_code = {}
    for r in rows:
        agg = by_code.setdefault(r["fund_code"], {"records": [], "shares": Decimal("0"),
                                                  "cost": Decimal("0"), "first_date": None,
                                                  "pending": False, "pending_amount": None})
        agg["records"].append(r)
        agg["shares"] += Decimal(r["shares"])
        agg["cost"] += Decimal(r["cost_amount"])
        if r["shares_pending"]:
            agg["pending"] = True
            if agg["pending_amount"] is None and r["pending_amount"] is not None:
                agg["pending_amount"] = Decimal(r["pending_amount"])
        if agg["first_date"] is None or r["buy_date"] < agg["first_date"]:
            agg["first_date"] = r["buy_date"]
    return by_code, meta, cats


def _holding_totals(items):
    """Summary over per-fund (cost, mv, day) Decimal triples.

    cost counts every non-pending fund (pending passes 0); mv is None
    when the fund has no usable NAV; day is None when the day P&L is
    not computable. Same rules as the old inline totals: profit uses
    valued funds only, profit_rate divides by valued cost (the cost
    of the valued funds only -- the numerator covers nothing else),
    and the day rate divides by yesterday's market value of the
    day-computable funds only (their market value - day profit). A
    fund with day None (e.g. first NAV, no prev) contributes its
    market value to neither the day denominator nor day profit.
    Up/down split counts the sign of the day P&L rounded to cents
    (the displayed value, same as _holding_money); a sub-cent move
    or an uncomputable day is flat.
    Shared by the total card and the per-category headers.
    """
    total_cost = Decimal("0")
    valued_mv = Decimal("0")
    valued_cost = Decimal("0")
    valued_day = Decimal("0")
    valued_day_mv = Decimal("0")
    n_valued = n_day = 0
    up = down = flat = 0
    for cost, mv, day in items:
        total_cost += cost
        if mv is not None:
            valued_mv += mv
            valued_cost += cost
            n_valued += 1
        if day is not None:
            valued_day += day
            if mv is not None:
                valued_day_mv += mv
            n_day += 1
        # Split by the day P&L as displayed (rounded to cents, the same
        # value _holding_money exposes as day_profit): +0.004 shows as
        # ¥0.00, so it counts flat, not up. None (e.g. first NAV, no
        # prev) still counts flat.
        d = _holding_money(day)
        if d is not None and d > 0:
            up += 1
        elif d is not None and d < 0:
            down += 1
        else:
            flat += 1
    profit = valued_mv - valued_cost if n_valued else None
    return {
        "market_value": _holding_money(valued_mv) if n_valued else None,
        "cost": _holding_money(total_cost),
        "profit": _holding_money(profit) if profit is not None else None,
        "profit_rate": round(float(profit / valued_cost * 100), 2) if (profit is not None and valued_cost) else None,
        "day_profit": _holding_money(valued_day) if n_day else None,
        "day_profit_rate": round(float(valued_day / (valued_day_mv - valued_day) * 100), 2)
            if (n_day and (valued_day_mv - valued_day) != 0) else None,
        "fund_count": len(items),
        "valued_fund_count": n_valued,
        "up_count": up,
        "down_count": down,
        "flat_count": flat,
    }


def _aggregate_holdings(uid, now=None):
    """(funds, summary): per-fund aggregates + totals, cache reads only.

    V = Q x NAV; G = V - C; R = G / C; G_day = Q x (NAV_today - prev NAV).
    Totals sum valued funds only and are None when nothing is valued;
    total_profit_rate uses valued cost as denominator (the numerator
    covers valued funds only).
    Pending funds (shares awaiting a confirmed NAV) report no NAV /
    market value / profit — the TrueNAV estimate is never used to value
    them — and stay out of every money total; only fund_count counts
    them, and pending_fund_count says how many.
    """
    now = now or datetime.now(CN_TZ)
    today = now.date()
    by_code, meta, cats = _holdings_grouped(uid)
    prefs = {}
    pref_cats = {}
    with db() as conn:
        for r in conn.execute(
                "SELECT fund_code, dividend_mode, category FROM user_holding_prefs WHERE user_id=?",
                (uid,)).fetchall():
            prefs[r["fund_code"]] = r["dividend_mode"]
            pref_cats[r["fund_code"]] = r["category"] or ""
    nav_map = _holding_nav_map(uid, list(by_code), now)
    official_map = _holding_official_nav_map(list(by_code))
    cat_idx = {name: i for i, name in enumerate(cats)}
    funds, items, n_pending = [], [], 0
    for code, agg in by_code.items():
        m = meta.get(code)
        cat = pref_cats.get(code, "")
        pending = agg["pending"]
        if pending:
            n_pending += 1
        nav, nav_type, nav_date, prev = nav_map[code]
        q, c = agg["shares"], agg["cost"]
        if pending:
            # No confirmed NAV: nothing is computable from a NAV, and
            # the estimate is not a substitute — force all NAV-derived
            # figures to None; the card shows 净值缺失，等待录入.
            # The pending cost stays out of the summary money totals.
            nav = nav_type = nav_date = prev = None
        mv = q * nav if nav is not None else None
        profit = mv - c if mv is not None else None
        day = q * (nav - Decimal(str(prev))) if (mv is not None and prev is not None) else None
        items.append({"group_id": cat, "group_name": cat or "未分组",
                      "cost": c if not pending else Decimal("0"), "mv": mv, "day": day,
                      "pending": pending})
        onav, onav_date = official_map.get(code, (None, None))
        if pending:
            onav = onav_date = None
        cmv = q * onav if onav is not None else None
        cprofit = cmv - c if cmv is not None else None
        pend_amt = agg["pending_amount"]
        funds.append({
            "fund_code": code,
            "fund_name": m["fund_name"] if m else code,
            "group_id": cat,
            "group_name": cat or "未分组",
            "nav": float(nav) if nav is not None else None,
            "nav_type": nav_type,
            "nav_date": nav_date,
            "confirmed_nav": float(onav) if onav is not None else None,
            "confirmed_nav_date": onav_date,
            "confirmed_amount": _holding_money(cmv),
            "confirmed_profit": _holding_money(cprofit),
            "dividend_mode": prefs.get(code, "reinvest"),
            "shares_pending": pending,
            # Provisional entry figures while pending, so the edit
            # drawer can prefill the amount / profit the user entered;
            # None once shares are known.
            "pending_amount": _holding_money(pend_amt) if pending else None,
            "pending_profit": _holding_money(pend_amt - c) if pending else None,
            "total_shares": None if pending else str(q),
            "total_cost": _holding_money(c),
            "avg_cost": round(float(c / q), 4) if q else None,
            "market_value": _holding_money(mv),
            "profit": _holding_money(profit),
            "profit_rate": round(float(profit / c * 100), 2) if (profit is not None and c) else None,
            "day_profit": _holding_money(day),
            "holding_days": (today - date.fromisoformat(agg["first_date"])).days,
            "records": [{
                "id": r["id"], "buy_date": r["buy_date"], "shares": r["shares"],
                "cost_amount": r["cost_amount"],
                "shares_pending": bool(r["shares_pending"]),
                "created_at": r["created_at"], "updated_at": r["updated_at"],
            } for r in agg["records"]],
        })
    funds.sort(key=lambda f: (0 if f["group_id"] else 1, cat_idx.get(f["group_id"], len(cat_idx)),
                              -(f["market_value"] or 0)))
    tot = _holding_totals([(it["cost"], it["mv"], it["day"]) for it in items])
    summary = {
        "total_market_value": tot["market_value"],
        "total_cost": tot["cost"],
        "total_profit": tot["profit"],
        "total_profit_rate": tot["profit_rate"],
        # True when any fund counted in total_profit is valued off
        # a TrueNAV estimate (nav_type == "estimate"); the frontend
        # shows the same 估算 tag as the per-fund card. Pending /
        # unvalued funds never set it (market_value is None).
        "profit_estimated": any(
            f["nav_type"] == "estimate" and f["market_value"] is not None
            for f in funds),
        "total_day_profit": tot["day_profit"],
        "total_day_profit_rate": tot["day_profit_rate"],
        "fund_count": tot["fund_count"],
        "valued_fund_count": tot["valued_fund_count"],
        "pending_fund_count": n_pending,
        "up_count": tot["up_count"],
        "down_count": tot["down_count"],
        "flat_count": tot["flat_count"],
    }
    # Per-category summaries, same helper and rules as the total above.
    # Groups follow first-appearance order; the frontend looks them up
    # by group_name, so order does not matter.
    groups, by_gid = [], {}
    for it in items:
        g = by_gid.get(it["group_id"])
        if g is None:
            g = {"group_id": it["group_id"], "group_name": it["group_name"],
                 "items": [], "pending": 0}
            by_gid[it["group_id"]] = g
            groups.append(g)
        g["items"].append((it["cost"], it["mv"], it["day"]))
        if it["pending"]:
            g["pending"] += 1
    summary["groups"] = [
        {"group_id": g["group_id"], "group_name": g["group_name"],
         "pending_fund_count": g["pending"],
         **_holding_totals(g["items"])} for g in groups
    ]
    return funds, summary


# --- Holdings screenshot OCR (OCR.space) ---------------------------------
_OCR_CODE_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")
# A money amount: optional sign, optional thousands separators, exactly
# 2 decimals. The lookarounds keep NAVs (1.2345) and percentages
# (+2.45%) out: a 2-decimal match must not be followed by another digit
# or '%', and must not start mid-number.
_OCR_AMOUNT_RE = re.compile(r"(?<![\d.])([+-]?\d[\d,]*\.\d{2})(?![\d%])")
_OCR_NAME_LABELS = ("持有金额", "持有收益", "持有市值", "累计收益", "当日收益",
                    "基金代码", "市值", "份额", "净值", "日涨幅", "涨跌幅", "累计净值")
_OCR_FULLWIDTH = str.maketrans({"，": ",", "．": ".", "＋": "+", "－": "-"})
# Lines that end a fund's block: index / market section headers
# and action buttons OCR reads after the list (养基宝 puts a
# Nasdaq strip, Alipay a 管理组合 footer, after the funds).
# Without this the last fund swallows the tail numbers as its
# own amount / profit (纳斯达克 24479.21 landing on 易方达's
# 5,294.25, 上证指数 -22.45 polluting the last fund's profit).
_OCR_TAIL_MARKERS = ("纳斯达克", "上证指数", "深证成指", "恒生指数",
                     "道琼斯", "标普500", "批量加减仓", "新增持有",
                     "管理组合", "添加资产")


def _looks_like_image(raw: bytes) -> bool:
    """True for PNG / JPEG / GIF / BMP / WebP by magic bytes."""
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return True
    if raw[:3] == b"\xff\xd8\xff":
        return True
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return True
    if raw[:2] == b"BM":
        return True
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return True
    return False


def _ocr_amounts(line: str):
    """[(signed, Decimal)] money amounts found on one OCR text line."""
    # OCR often jams two adjacent columns together ("0.00-2,593.80"):
    # split a '-' that joins two amount-like tokens so the second
    # number keeps its sign instead of being read as unsigned.
    line = re.sub(r"(\d)-(?=\d[\d,]*\.\d{2}(?![\d%]))", r"\1 -", line)
    # OCR also detaches a sign from its number ("- 9,650.06"):
    # reattach it so the amount keeps its sign.
    line = re.sub(r"([+-])\s+(?=\d)", r"\1", line)
    out = []
    for m in _OCR_AMOUNT_RE.finditer(line):
        tok = m.group(1)
        try:
            out.append((tok[0] in "+-", Decimal(tok.replace(",", ""))))
        except InvalidOperation:
            continue
    return out


def _ocr_name(line: str) -> str:
    """Fund name guess from a code line: code, amounts and common
    labels stripped, the rest collapsed. Tokens that are purely
    numeric (a NAV like 1.2345, a percentage like +2.45%) are dropped;
    names that legitimately contain digits (e.g. 沪深300) are kept.
    May be empty."""
    s = _OCR_CODE_RE.sub(" ", line)
    s = _OCR_AMOUNT_RE.sub(" ", s)
    for lab in _OCR_NAME_LABELS:
        s = s.replace(lab, " ")
    s = re.sub(r"[:：·•\-–—|/\\]+", " ", s)
    words = [w for w in re.split(r"\s+", s)
             if w and not re.fullmatch(r"[+-]?[\d,]*\.?\d+%?", w)]
    return " ".join(words)


def _ocr_name_line(line: str) -> str:
    """Fund name from a code-less line, or "" when it is not a
    fund-name line: the cleaned name must end in a share-class
    letter (A/C/...) and hold at least 3 CJK chars, so header lines
    (资产 / 占比 / 管理组合 / ...) and stray tokens (5G) never
    match. Two bare-name shapes are also accepted, because Alipay
    shows some funds without a class letter: a name ending in a
    close paren (华夏移动互联灵活配置混合（QDII）, >= 6 CJK, no
    digits, so 资产（元） never matches) and a long pure-CJK line
    (摩根太平洋科技人民币对冲累计, >= 8 CJK). 养基宝 cuts long
    names with an ellipsis ("华夏移动互联灵活…"), so a trailing
    … / ... is stripped first and a truncated name (>= 6 pure CJK)
    anchors too; the lookup then resolves the prefix. Used for
    screenshots that show names but no codes (Alipay / 养基宝
    holdings lists); the code is resolved later by name lookup.
    """
    name = _ocr_name(line.replace("清仓", " "))
    if not name:
        return ""
    truncated = bool(re.search(r"(…|\.\.\.)$", name))
    if truncated:
        name = re.sub(r"(…|\.\.\.)+$", "", name)
    cjk = len(re.findall(r"[\u4e00-\u9fff]", name))
    if re.search(r"[A-Za-z]$", name):
        return name if cjk >= 3 else ""
    if name.endswith(("）", ")")) and cjk >= 6 and not re.search(r"\d", name):
        return name
    if re.fullmatch(r"[\u4e00-\u9fff]{8,}", name):
        return name
    if truncated and cjk >= 6 and re.fullmatch(r"[\u4e00-\u9fff]+", name):
        return name
    return ""


def _parse_ocr_holdings(text: str):
    """(funds, ignored, named) parsed out of OCR.space recognized text.

    One fund per 6-digit code, or per fund-name line when the
    screenshot shows no codes (Alipay-style lists): the block for an
    anchor runs from its line until the next anchor's line (amounts
    may sit on the same line or the lines below it). Inside a block
    the largest unsigned amount is the holding amount; the holding
    profit is the 2nd signed amount (+/-) when there are 2 or more
    (Alipay column order: 日收益 / 持有收益 / 累计收益), else the
    only one, else "0". A block whose largest amount is 0 is a
    cleared position and is skipped. Codes with no amount in their
    block (or on the line directly above it) and duplicate codes /
    names are dropped and counted in ``ignored``. ``named`` holds
    name-only candidates (name / amount / profit, no code yet) for
    the caller to resolve by name lookup. Names come from the
    code line with numbers stripped.
    """
    lines = (text or "").translate(_OCR_FULLWIDTH).splitlines()
    anchors = []  # (line_idx, kind, code_or_name) in document order
    for i, line in enumerate(lines):
        codes = _OCR_CODE_RE.findall(line)
        if codes:
            for code in codes:
                anchors.append((i, "code", code))
        else:
            name = _ocr_name_line(line)
            if name:
                anchors.append((i, "name", name))
    funds, named, seen, seen_names, ignored = [], [], set(), set(), 0
    for pos, (li, kind, key) in enumerate(anchors):
        if kind == "code" and key in seen:
            ignored += 1
            continue
        if kind == "name" and key in seen_names:
            ignored += 1
            continue
        end = anchors[pos + 1][0] if pos + 1 < len(anchors) else len(lines)
        if end <= li:
            end = li + 1
        amounts = []
        for j, ln in enumerate(lines[li:end]):
            # The last fund's block runs to the end of the text, so
            # stop at the index strip / action buttons after the
            # list (see _OCR_TAIL_MARKERS); the anchor line itself
            # (j == 0) is never a tail marker.
            if j and any(m in ln for m in _OCR_TAIL_MARKERS):
                break
            amounts.extend(_ocr_amounts(ln))
        if not amounts and li > 0 and not _OCR_CODE_RE.search(lines[li - 1]):
            amounts.extend(_ocr_amounts(lines[li - 1]))
        unsigned = [v for signed, v in amounts if not signed]
        if not unsigned or max(unsigned) == 0:
            ignored += 1
            continue
        signed = [v for signed, v in amounts if signed]
        profit = _dec_str(signed[1]) if len(signed) >= 2 else (
            _dec_str(signed[0]) if signed else "0")
        if kind == "code":
            seen.add(key)
            funds.append({"fund_code": key, "name": _ocr_name(lines[li]),
                          "amount": _dec_str(max(unsigned)), "profit": profit})
        else:
            seen_names.add(key)
            named.append({"name": key, "amount": _dec_str(max(unsigned)),
                          "profit": profit})
    return funds, ignored, named


def _ocr_norm_name(name: str, loose: bool = False) -> str:
    """Canonical form for comparing an OCR fund name with an
    Eastmoney NAME. NFKC folds full-width brackets/letters to
    half-width, spaces go, OCR's 'QDIl' (lowercase L for capital
    I) becomes 'QDII', and a trailing '累计' (Alipay's
    accumulation-share suffix, not part of the official name) is
    dropped. The loose form additionally drops currency and
    fund-type qualifiers (人民币 / 美元… / 灵活配置 / (QDII))
    that Alipay's display names sometimes omit or add, so a
    display name can still resolve to its official name."""
    s = unicodedata.normalize("NFKC", name or "")
    s = re.sub(r"\s+", "", s)
    s = s.replace("QDIl", "QDII")
    if s.endswith("累计"):
        s = s[:-2]
    if loose:
        for tok in ("美元现汇", "美元现钞", "人民币", "美元", "灵活配置", "(QDII)"):
            s = s.replace(tok, "")
    return s


# Qualifier words that may differ between a screenshot's display
# name and Eastmoney's official NAME (currency, fund type, QDII
# marker, accumulation suffix). Used only to judge the leftover
# tail of a longest-common-prefix match, never to equate two full
# names: "XX混合" and "XX股票" are different funds.
_OCR_PREFIX_TAIL_TOKENS = ("美元现汇", "美元现钞", "人民币", "美元",
                           "港币", "灵活配置", "灵活", "混合型", "股票型",
                           "债券型", "指数型", "货币", "混合", "股票",
                           "债券", "指数", "(QDII)", "QDII", "累计")
_OCR_SHARE_CLASSES = ("A", "B", "C", "D", "E", "F", "H", "I", "T")


def _ocr_tail_explainable(tail: str) -> bool:
    """True when a leftover name tail carries no fund-identifying
    information: only qualifier words (or a truncated one -- the
    OCR name may end mid-word) or a trailing share-class letter."""
    s = tail
    while s:
        for tok in sorted(_OCR_PREFIX_TAIL_TOKENS, key=len, reverse=True):
            if s.startswith(tok):
                s = s[len(tok):]
                break
        else:
            if len(s) == 1 and s in _OCR_SHARE_CLASSES:
                return True
            if any(tok.startswith(s) for tok in _OCR_PREFIX_TAIL_TOKENS):
                return True
            return False
    return True


def _ocr_prefix_match(ocr_name: str, official_name: str) -> bool:
    """True when an OCR (possibly truncated) name identifies an
    official NAME by prefix: either the official name starts with
    the OCR name, or the two share a >= 6 CJK longest common prefix
    whose tails on both sides are only qualifier words (华夏's
    display "灵活" vs the official "混合": both tails explainable).
    """
    want = _ocr_norm_name(ocr_name)
    got = _ocr_norm_name(official_name)
    if len(want) < 6:
        return False
    if got.startswith(want):
        return True
    n = 0
    for a, b in zip(want, got):
        if a != b:
            break
        n += 1
    lcp = want[:n]
    if len(re.findall(r"[\u4e00-\u9fff]", lcp)) < 6:
        return False
    return (_ocr_tail_explainable(want[n:])
            and _ocr_tail_explainable(got[n:]))


def _ocr_pick_prefix_code(cands, prefer_codes):
    """Pick one code out of prefix-matched candidates, or None when
    they cannot be told apart: a single candidate wins; otherwise
    one the user already holds / watches wins; otherwise candidates
    that differ only by currency share (one loose name) fall back
    to the RMB one, like the loose-equality pass. Anything else is
    genuinely ambiguous and must go to ignored_names, never a
    silent guess (notably A/C/D/T share classes)."""
    if not cands:
        return None
    if len(cands) == 1:
        return cands[0]["CODE"]
    prefer = prefer_codes or set()
    held = [d for d in cands if d["CODE"] in prefer]
    if len(held) == 1:
        return held[0]["CODE"]
    if len({_ocr_norm_name(d.get("NAME"), loose=True) for d in cands}) == 1:
        for d in cands:
            if "人民币" in (d.get("NAME") or ""):
                return d["CODE"]
        return cands[0]["CODE"]
    return None


async def _ocr_lookup_code_by_name(name: str, prefer_codes=None):
    """Fund code for a fund NAME via Eastmoney FundSearchAPI, or
    None when no match is a fund (or the service errors). The OCR
    name is compared in canonical form (see _ocr_norm_name), first
    strictly, then loosely with currency/type qualifiers dropped;
    when the loose pass matches several share classes, the RMB
    one wins (the usual Alipay holding). A truncated display name
    (养基宝 cuts long names with …) then falls back to prefix
    matching (see _ocr_prefix_match); ambiguous prefixes resolve
    to a code the user already holds / watches (prefer_codes),
    else None -- never a silent guess among share classes. Used by
    the OCR import for screenshots that show names but no codes:
    the name is resolved here, in the endpoint, never inside the
    sync parser.
    """
    from urllib.parse import quote
    try:
        resp = await upstream_get(
            "https://fundsuggest.eastmoney.com/FundSearch/api/FundSearchAPI.ashx?m=1&key="
            + quote(name))
        data = resp.json()
    except Exception:
        return None
    cands = [d for d in data.get("Datas", [])
             if d.get("CODE") and _is_fund_entry(d)]
    want = _ocr_norm_name(name)
    for d in cands:
        if _ocr_norm_name(d.get("NAME")) == want:
            return d["CODE"]
    want_loose = _ocr_norm_name(name, loose=True)
    loose = [d for d in cands
             if _ocr_norm_name(d.get("NAME"), loose=True) == want_loose]
    if loose:
        for d in loose:
            if "人民币" in (d.get("NAME") or ""):
                return d["CODE"]
        return loose[0]["CODE"]
    prefix = [d for d in cands if _ocr_prefix_match(name, d.get("NAME"))]
    return _ocr_pick_prefix_code(prefix, prefer_codes)


async def _ocrspace_text(raw: bytes, filename: str, content_type: str) -> str:
    """Recognized text for an image via OCR.space, or 502 when the
    service errors / times out. Callers only ever see a short Chinese
    message, never the raw upstream error."""
    ticket = None
    try:
        ticket = await _upstream_manager.acquire("ocrspace", OCRSPACE_API_URL)
        resp = await _http_client().post(
            OCRSPACE_API_URL,
            data={"apikey": OCRSPACE_API_KEY, "language": "chs",
                  "OCREngine": "2", "isOverlayRequired": "false"},
            files={"file": (filename or "upload.png", raw,
                            content_type or "application/octet-stream")},
            timeout=30.0)
    except _upstream_reg.UpstreamSuppressed:
        raise HTTPException(502, "识别服务暂时不可用，请稍后再试")
    except httpx.HTTPError as e:
        _upstream_manager.record(
            "ocrspace", False, f"{type(e).__name__}: {e}", ticket)
        raise HTTPException(502, "识别服务暂时不可用，请稍后再试")
    finally:
        _upstream_manager.release(ticket)
    if resp.status_code != 200:
        _upstream_manager.record(
            "ocrspace", False, f"HTTP {resp.status_code}", ticket)
        raise HTTPException(502, "识别服务暂时不可用，请稍后再试")
    try:
        payload = resp.json()
    except ValueError:
        _upstream_manager.record("ocrspace", False, "非 JSON 响应", ticket)
        raise HTTPException(502, "识别服务返回异常，请稍后再试")
    if payload.get("IsErroredOnProcessing"):
        _upstream_manager.record("ocrspace", False, "IsErroredOnProcessing",
                                 ticket)
        raise HTTPException(502, "识别失败，请换一张更清晰的截图再试")
    _upstream_manager.record("ocrspace", True, ticket=ticket)
    results = payload.get("ParsedResults") or []
    if not results:
        return ""
    return results[0].get("ParsedText") or ""


@app.get("/api/holdings")
async def get_holdings(session: Optional[str] = Cookie(default=None)):
    uid = current_user_id(session)
    # A pending holding recovers the moment its official NAV lands:
    # the read that first sees the NAV backfills shares, so the card
    # is normal again on this very response. No background loop.
    _backfill_pending_shares(uid)
    _migrate_holding_categories(uid)
    # Same placeholder-name backfill as /api/watchlist (names here also
    # come from user_funds).
    _schedule_placeholder_name_resolves(uid)
    funds, summary = _aggregate_holdings(uid)
    # Keep the TrueNAV payload warm for the next read without ever
    # blocking this one: same background-refresh-on-stale rule as
    # /api/estimates (a refresh only recomputes from already-warm
    # caches; it never runs a cold upstream fetch on this path).
    hit = _est_cache.get(uid)
    if (hit is None or time.time() - hit[0] > _EST_STALE_MAX) and uid not in _est_tasks:
        _est_tasks[uid] = asyncio.create_task(_refresh_estimates(uid))
    with db() as conn:
        cats = holding_category_order(conn, uid)
    return {"summary": summary, "funds": funds, "categories": cats}


@app.post("/api/holdings")
async def add_holding(body: AddHoldingBody, session: Optional[str] = Cookie(default=None)):
    """Opening entry for one fund (2026-12-01 model): the user enters
    holding amount / profit / days, the backend converts them with the
    fund's latest official confirmed NAV only (today's TrueNAV estimate
    is never used, so the editable profit stays anchored to the
    confirmed NAV) into shares / cost / buy_date and stores one opening buy
    record. Holdings and watchlist are independent: no auto-join.
    One opening record per fund per user in v1 (top-ups come later).
    Pass overwrite=true (screenshot re-import) to replace the fund's
    existing records with the new entry instead of a 400.
    A fund with no confirmed NAV yet is still accepted: the record is
    stored pending (shares wait for the first official NAV, see
    _backfill_pending_shares) instead of a 400."""
    uid = current_user_id(session)
    code = body.fund_code.strip()
    if not FUND_CODE_RE.fullmatch(code):
        raise HTTPException(400, "基金代码需为 6 位数字")
    amount = _check_holding_amount(body.market_value)
    profit = _check_holding_profit(body.profit)
    days = _check_holding_days(body.holding_days)
    mode = (body.dividend_mode or "reinvest").strip()
    if mode not in ("cash", "reinvest"):
        raise HTTPException(400, "分红方式需为 cash 或 reinvest")
    cost = amount - profit
    if cost <= 0:
        raise HTTPException(400, "持有收益不能大于等于持有金额")
    today = datetime.now(CN_TZ).date()
    nav, nav_type = _holding_entry_nav(code)
    if nav is None:
        # No confirmed NAV yet: still accept the entry as pending.
        # Cost and buy_date need no NAV; shares wait for the first
        # official NAV (backfilled on the next GET /api/holdings).
        shares, cost_s, buy_date = "0", _dec_str(cost), (today - timedelta(days=days)).isoformat()
        pending, pending_amount = True, _dec_str(amount)
    else:
        shares, cost_s, buy_date = _holding_convert(amount, profit, days, nav, today)
        if Decimal(shares) <= 0:
            raise HTTPException(400, "换算份额必须大于 0")
        pending, pending_amount = False, None
    with db() as conn:
        dup = conn.execute(
            "SELECT 1 FROM user_holdings WHERE user_id=? AND fund_code=? LIMIT 1",
            (uid, code)).fetchone()
        if dup and not body.overwrite:
            raise HTTPException(400, "该基金已有持仓记录，请在持仓详情页编辑")
        if dup:
            # Overwrite (screenshot re-import): drop every old record
            # of this fund — including pending ones — so only the new
            # opening entry survives. Same transaction as the insert.
            conn.execute(
                "DELETE FROM user_holdings WHERE user_id=? AND fund_code=?",
                (uid, code))
        cur = conn.execute(
            "INSERT INTO user_holdings(user_id, fund_code, buy_date, shares, cost_amount, shares_pending, pending_amount, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (uid, code, buy_date, shares, cost_s, 1 if pending else 0, pending_amount, now_iso(), now_iso()))
        hid = cur.lastrowid
        conn.execute(
            "INSERT INTO user_holding_prefs(user_id, fund_code, dividend_mode, updated_at) "
            "VALUES(?,?,?,?) ON CONFLICT(user_id, fund_code) DO UPDATE SET "
            "dividend_mode=excluded.dividend_mode, updated_at=excluded.updated_at",
            (uid, code, mode, now_iso()))
        # Warm this fund's valuation caches (holdings may live outside
        # the watchlist, so the prewarm pool would never pick it up).
        conn.execute(
            "INSERT INTO prewarm_queue(fund_code, status, priority, attempts, updated_at) "
            "VALUES(?,'pending',1,0,?) ON CONFLICT(fund_code) DO UPDATE SET priority=1",
            (code, time.time()))
    asyncio.create_task(_prewarm_one_guarded(code))
    # Holdings-only funds join the series union: recompute payloads in
    # the background so curve/estimate caches include the new fund
    # without waiting for the next poll cycle.
    _schedule_user_refresh(uid, warm_code=code)
    return {"ok": True, "id": hid, "fund_code": code,
            "shares": None if pending else shares, "shares_pending": pending,
            "cost_amount": cost_s,
            "buy_date": buy_date, "nav_type": nav_type, "dividend_mode": mode}


@app.post("/api/holdings/ocr")
async def ocr_holdings(file: UploadFile = File(...),
                       session: Optional[str] = Cookie(default=None)):
    """Recognize funds from a holdings screenshot (OCR.space).

    Upload one screenshot (<= 1MB, the free-tier limit); the response
    lists the funds found (fund_code / name / amount / profit as
    strings, has_holdings for funds already held) for the frontend
    review table — nothing is created here, batch creation reuses
    POST /api/holdings. Codes are only checked for the 6-digit shape,
    never for existence, like every other holdings input; screenshots
    without codes resolve each fund name to a code by exact-name
    lookup, and names that do not resolve are listed in
    ignored_names. This path never triggers a valuation cold compute.
    """
    uid = current_user_id(session)
    if not OCRSPACE_API_KEY:
        raise HTTPException(503, "未配置 OCR 识别服务，请联系管理员")
    raw = await file.read()
    if not raw:
        raise HTTPException(400, "图片文件为空")
    if len(raw) > OCRSPACE_MAX_FILE_BYTES:
        raise HTTPException(400, "图片过大（上限 1MB）")
    if not _looks_like_image(raw):
        raise HTTPException(400, "不是有效的图片文件")
    text = await _ocrspace_text(raw, file.filename or "upload.png",
                                file.content_type or "")
    funds, ignored, named = _parse_ocr_holdings(text)
    # Name-only candidates (screenshots without codes): resolve the
    # code by exact-name lookup; unmatched names go to ignored_names
    # for the frontend to list instead of silently dropping them.
    ignored_names = []
    known_codes = {f["fund_code"] for f in funds}
    # Prefix matches (truncated display names) resolve against
    # funds the user already holds / watches first.
    prefer_codes = set()
    with db() as conn:
        prefer_codes |= {r["fund_code"] for r in conn.execute(
            "SELECT fund_code FROM user_holdings WHERE user_id=?",
            (uid,)).fetchall()}
        prefer_codes |= {r["fund_code"] for r in conn.execute(
            "SELECT fund_code FROM user_funds WHERE user_id=?",
            (uid,)).fetchall()}
    for cand in named:
        code = await _ocr_lookup_code_by_name(cand["name"], prefer_codes)
        if code is None:
            ignored_names.append(cand["name"])
            continue
        if code in known_codes:
            continue
        known_codes.add(code)
        funds.append({"fund_code": code, "name": cand["name"],
                      "amount": cand["amount"], "profit": cand["profit"]})
    held = set()
    if funds:
        with db() as conn:
            q = ("SELECT fund_code FROM user_holdings WHERE user_id=? "
                 "AND fund_code IN (%s)" % ",".join("?" * len(funds)))
            held = {r["fund_code"] for r in conn.execute(
                q, (uid, *[f["fund_code"] for f in funds])).fetchall()}
    for f in funds:
        f["has_holdings"] = f["fund_code"] in held
    return {"funds": funds, "ignored": ignored, "ignored_names": ignored_names}


@app.put("/api/holdings/{holding_id}")
def update_holding(holding_id: int, body: UpdateHoldingBody, session: Optional[str] = Cookie(default=None)):
    """Edit an opening record by amount / profit / days only: the same
    conversion as POST (latest official confirmed NAV only) re-derives
    shares / cost / buy_date. Amount or profit alone recomputes against
    the current stored cost / shares; days alone only moves buy_date
    and needs no NAV. A pending record (no confirmed NAV yet) edits
    amount / profit without any NAV — cost recomputes, shares stay
    pending; once a NAV has landed the edit converts normally and
    clears the pending marker."""
    uid = current_user_id(session)
    if body.fund_code is not None or body.user_id is not None:
        raise HTTPException(400, "基金代码与用户不可修改")
    amount = profit = days = None
    if body.market_value is not None:
        amount = _check_holding_amount(body.market_value)
    if body.profit is not None:
        profit = _check_holding_profit(body.profit)
    if body.holding_days is not None:
        days = _check_holding_days(body.holding_days)
    if amount is None and profit is None and days is None:
        raise HTTPException(400, "没有可修改的字段")
    today = datetime.now(CN_TZ).date()
    with db() as conn:
        row = conn.execute(
            "SELECT fund_code, buy_date, shares, cost_amount, shares_pending, pending_amount FROM user_holdings WHERE id=? AND user_id=?",
            (holding_id, uid)).fetchone()
        if row is None:
            raise HTTPException(404, "记录不存在")
        updates = {}
        if amount is not None or profit is not None:
            was_pending = bool(row["shares_pending"])
            nav, _nav_type = _holding_entry_nav(row["fund_code"])
            if was_pending and nav is None:
                # Still no confirmed NAV: cost recomputes from amount /
                # profit alone, no NAV needed; shares stay pending
                # against the stored amount.
                cur_cost = Decimal(row["cost_amount"])
                cur_amount = Decimal(row["pending_amount"])
                amount = amount if amount is not None else cur_amount
                profit = profit if profit is not None else amount - cur_cost
                cost = amount - profit
                if cost <= 0:
                    raise HTTPException(400, "持有收益不能大于等于持有金额")
                updates["cost_amount"] = _dec_str(cost)
                updates["pending_amount"] = _dec_str(amount)
            else:
                if nav is None:
                    raise HTTPException(400, "该基金暂无确认净值，无法修改持仓")
                if was_pending and amount is None:
                    # NAV landed since entry: a profit-only edit keeps
                    # the stored pending amount as the amount.
                    amount = Decimal(row["pending_amount"])
                cur_shares = Decimal(row["shares"])
                cur_cost = Decimal(row["cost_amount"])
                amount = amount if amount is not None else cur_shares * nav
                profit = profit if profit is not None else amount - cur_cost
                cost = amount - profit
                if cost <= 0:
                    raise HTTPException(400, "持有收益不能大于等于持有金额")
                shares, cost_s, _bd = _holding_convert(amount, profit, 0, nav, today)
                if Decimal(shares) <= 0:
                    raise HTTPException(400, "换算份额必须大于 0")
                updates["shares"] = shares
                updates["cost_amount"] = cost_s
                if was_pending:
                    updates["shares_pending"] = 0
                    updates["pending_amount"] = None
        if days is not None:
            updates["buy_date"] = (today - timedelta(days=days)).isoformat()
        updates["updated_at"] = now_iso()
        conn.execute(
            "UPDATE user_holdings SET %s WHERE id=? AND user_id=?" % ", ".join(f"{k}=?" for k in updates),
            (*updates.values(), holding_id, uid))
    return {"ok": True, "id": holding_id}


@app.delete("/api/holdings/{holding_id}")
def delete_holding(holding_id: int, session: Optional[str] = Cookie(default=None)):
    uid = current_user_id(session)
    with db() as conn:
        cur = conn.execute("DELETE FROM user_holdings WHERE id=? AND user_id=?", (holding_id, uid))
    if cur.rowcount == 0:
        raise HTTPException(404, "记录不存在")
    # Deleting a holding never deletes the watchlist entry or its
    # category, and never clears valuation caches.
    return {"ok": True}


@app.put("/api/holdings/{fund_code}/dividend-mode")
def set_dividend_mode(fund_code: str, body: DividendModeBody, session: Optional[str] = Cookie(default=None)):
    """Per-fund dividend mode (v1 stores the choice only; no payout
    handling yet — there is no dividend data source)."""
    uid = current_user_id(session)
    code = fund_code.strip()
    if not FUND_CODE_RE.fullmatch(code):
        raise HTTPException(400, "基金代码需为 6 位数字")
    mode = (body.dividend_mode or "").strip()
    if mode not in ("cash", "reinvest"):
        raise HTTPException(400, "分红方式需为 cash 或 reinvest")
    with db() as conn:
        row = conn.execute(
            "SELECT 1 FROM user_holdings WHERE user_id=? AND fund_code=? LIMIT 1",
            (uid, code)).fetchone()
        if not row:
            raise HTTPException(404, "该基金暂无持仓记录")
        conn.execute(
            "INSERT INTO user_holding_prefs(user_id, fund_code, dividend_mode, updated_at) "
            "VALUES(?,?,?,?) ON CONFLICT(user_id, fund_code) DO UPDATE SET "
            "dividend_mode=excluded.dividend_mode, updated_at=excluded.updated_at",
            (uid, code, mode, now_iso()))
    return {"fund_code": code, "dividend_mode": mode}


# ---------------------------------------------------------------- holdings categories
# Holdings categories are a separate namespace from the watchlist
# categories (user_categories), split 2026-12-01: each side manages
# its own list, and a holding's group comes from user_holding_prefs
# (never from the watchlist relation any more).


def _mark_holding_cats_migrated(conn, uid):
    """Record that the user has taken control of holdings categories,
    so the one-time lazy migration never runs over hand-set values."""
    conn.execute("INSERT OR IGNORE INTO user_holding_cat_migrated(user_id, migrated_at) VALUES(?,?)",
                 (uid, now_iso()))


@app.post("/api/holding-categories/reorder")
def reorder_holding_categories(body: CategoryReorderBody, session: Optional[str] = Cookie(default=None)):
    """Reorder whole holdings categories."""
    uid = current_user_id(session)
    names = []
    for v in body.names:
        if not isinstance(v, str) or not v.strip():
            raise HTTPException(400, "分类名不能为空")
        names.append(v.strip())
    if len(names) != len(set(names)):
        raise HTTPException(400, "分类名不能重复")
    with db() as conn:
        existing = {r["name"] for r in conn.execute(
            "SELECT name FROM user_holding_categories WHERE user_id=?", (uid,)).fetchall()}
        if set(names) != existing:
            raise HTTPException(400, "分类列表不匹配，请刷新后重试")
        updated = 0
        for pos, name in enumerate(names):
            cur = conn.execute(
                "UPDATE user_holding_categories SET sort_order=? WHERE user_id=? AND name=?", (pos, uid, name)
            )
            updated += cur.rowcount
    return {"ok": True, "updated": updated}


@app.post("/api/holding-categories")
def create_holding_category(body: CategoryCreateBody, session: Optional[str] = Cookie(default=None)):
    uid = current_user_id(session)
    name = (body.name or "").strip()
    if not name or len(name) > 20:
        raise HTTPException(400, "分类名需 1-20 个字符")
    if name in RESERVED_CATEGORIES:
        raise HTTPException(400, "该分类名已被系统占用")
    with db() as conn:
        if conn.execute("SELECT 1 FROM user_holding_categories WHERE user_id=? AND name=?", (uid, name)).fetchone():
            raise HTTPException(400, "分类已存在")
        conn.execute(
            "INSERT INTO user_holding_categories(user_id, name, sort_order) VALUES(?,?,"
            "(SELECT COALESCE(MAX(sort_order),-1)+1 FROM user_holding_categories WHERE user_id=?))",
            (uid, name, uid),
        )
    return {"ok": True, "name": name}


@app.post("/api/holding-categories/rename")
def rename_holding_category(body: CategoryRenameBody, session: Optional[str] = Cookie(default=None)):
    uid = current_user_id(session)
    old = (body.old or "").strip()
    new = (body.new or "").strip()
    if not new or len(new) > 20:
        raise HTTPException(400, "分类名需 1-20 个字符")
    if new in RESERVED_CATEGORIES:
        raise HTTPException(400, "该分类名已被系统占用")
    with db() as conn:
        if not conn.execute("SELECT 1 FROM user_holding_categories WHERE user_id=? AND name=?", (uid, old)).fetchone():
            raise HTTPException(404, "分类不存在")
        if new != old and conn.execute("SELECT 1 FROM user_holding_categories WHERE user_id=? AND name=?", (uid, new)).fetchone():
            raise HTTPException(400, "分类已存在")
        conn.execute("UPDATE user_holding_categories SET name=? WHERE user_id=? AND name=?", (new, uid, old))
        conn.execute("UPDATE user_holding_prefs SET category=? WHERE user_id=? AND category=?", (new, uid, old))
    return {"ok": True, "name": new}


@app.post("/api/holding-categories/delete")
def delete_holding_category(body: CategoryDeleteBody, session: Optional[str] = Cookie(default=None)):
    uid = current_user_id(session)
    name = (body.name or "").strip()
    with db() as conn:
        if not conn.execute("SELECT 1 FROM user_holding_categories WHERE user_id=? AND name=?", (uid, name)).fetchone():
            raise HTTPException(404, "分类不存在")
        conn.execute("UPDATE user_holding_prefs SET category='' WHERE user_id=? AND category=?", (uid, name))
        conn.execute("DELETE FROM user_holding_categories WHERE user_id=? AND name=?", (uid, name))
    return {"ok": True}


@app.put("/api/holdings/{fund_code}/category")
def set_holding_category(fund_code: str, body: CategoryBody, session: Optional[str] = Cookie(default=None)):
    """Per-fund holdings category (empty = ungrouped). A non-empty
    name is created in the holdings category list when missing.
    Writing a category also marks the one-time migration as done, so
    a hand-set category made before the first GET /api/holdings is
    never overwritten by the lazy copy."""
    uid = current_user_id(session)
    code = fund_code.strip()
    if not FUND_CODE_RE.fullmatch(code):
        raise HTTPException(400, "基金代码需为 6 位数字")
    category = (body.category or "").strip()
    if len(category) > 20:
        raise HTTPException(400, "分类名最多 20 个字符")
    if category in RESERVED_CATEGORIES:
        raise HTTPException(400, "该分类名已被系统占用")
    with db() as conn:
        row = conn.execute(
            "SELECT 1 FROM user_holdings WHERE user_id=? AND fund_code=? LIMIT 1",
            (uid, code)).fetchone()
        if not row:
            raise HTTPException(404, "该基金暂无持仓记录")
        if category:
            conn.execute(
                "INSERT OR IGNORE INTO user_holding_categories(user_id, name, sort_order) VALUES(?,?,"
                "(SELECT COALESCE(MAX(sort_order),-1)+1 FROM user_holding_categories WHERE user_id=?))",
                (uid, category, uid))
        conn.execute(
            "INSERT INTO user_holding_prefs(user_id, fund_code, dividend_mode, category, updated_at) "
            "VALUES(?,?, 'reinvest', ?, ?) ON CONFLICT(user_id, fund_code) DO UPDATE SET "
            "category=excluded.category, updated_at=excluded.updated_at",
            (uid, code, category, now_iso()))
        _mark_holding_cats_migrated(conn, uid)
    return {"fund_code": code, "category": category}


@app.get("/api/estimates")
async def estimates(session: Optional[str] = Cookie(default=None)):
    uid = current_user_id(session)
    hit = _est_cache.get(uid)
    if hit is None:
        await _await_refresh(_est_tasks, uid)
        hit = _est_cache.get(uid)
    if hit is not None:
        computed_at, payload = hit
        age = time.time() - computed_at
        if age > _EST_TTL and uid not in _est_tasks:
            _est_tasks[uid] = asyncio.create_task(_refresh_estimates(uid))
        # Stale-while-revalidate: however old the cached payload is,
        # it is served immediately -- the request never waits on the
        # recompute (a failed refresh leaves the cache untouched, so
        # the old payload remains the fallback). age_s tells the
        # frontend how stale the paint is; it quietly re-pulls until
        # the background refresh lands, and the est warmer keeps
        # active users' payloads fresh in trading hours, so a stale
        # serve is a seconds-long bridge, not the norm.
        # data_flow_ok is attached per response (never baked into the
        # cached payload) so the banner reflects the current judgement.
        # Same for _stale_cache: a payload older than _EST_MAX_AGE
        # (refreshes failing for 10 minutes) is served with the 昨日缓存
        # flag, reusing the banner + per-card tag.
        return {**payload, "data_flow_ok": _data_flow_ok(),
                "_stale_cache": age > _EST_MAX_AGE,
                # Past _SERIES_STALE_MAX the paint is visibly old (user
                # returning after a long absence): flag it so the
                # frontend shows an updating banner instead of passing
                # minutes-old numbers off as live. Numbers still paint
                # instantly; the 3s catch-up replaces them.
                "stale": age > _SERIES_STALE_MAX,
                "age_s": int(age)}
    gen = _est_gen.get(uid, 0)
    payload = await _singleflight(f"est:{uid}", lambda: _compute_estimates(uid))
    if _est_gen.get(uid, 0) == gen:
        _cache_put(_est_cache, uid, (time.time(), payload), 256)
    return {**payload, "data_flow_ok": _data_flow_ok(), "_stale_cache": False,
            "stale": False, "age_s": 0}


# Per-user cache of the computed curve series: a full recompute touches
# holdings + trends + quotes for every fund and takes seconds, so page
# refreshes serve the cached series instantly. Fresh (<20s) -> returned
# as-is; stale -> returned immediately while a deduped background task
# recomputes; no entry -> computed synchronously.
_series_cache = {}   # uid -> (computed_at_epoch, series dict)
_series_tasks = {}   # uid -> asyncio.Task running _refresh_series
_series_gen = {}     # uid -> mutation counter; stale computes don't overwrite
_SERIES_TTL = 30
# An all-empty series (pre-open compute, or the first minutes after the
# open before holdings trends land) must not sit in cache for the full
# TTL: 2026-12-16 the curve only appeared minutes after the open
# because the empty result was served stale while refreshes trickled.
# Empty results revalidate after a few seconds instead.
_SERIES_EMPTY_TTL = 5
# Staleness bound kept from the pre-SWR policy (the tier-1 perf tests
# pin it): past this age a series used to make the request wait for
# the recompute, for fear of the curve visibly disagreeing with the
# live card (reported case: card +4.11% while the curve peaked at
# 2.44%). The handler now serves stale-while-revalidate like
# /api/estimates -- the sparkline's last point is overridden with the
# card value (sparkGeom) and cards render before curves, so only
# mid-curve staleness is at stake, and only for the seconds the
# background refresh takes.
_SERIES_STALE_MAX = 120


# ---------------------------------------------------------------- estimate re-anchoring (QDII narrow window)
# Moved from the frontend (2026-12-16): the card used to re-anchor
# est_nav/est_nav_ext in JS, but the holdings page values positions off
# the backend est_nav directly, so between a QDII NAV publishing in the
# afternoon and the US open that night it counted last night's US move
# twice. The backend now anchors once and both pages share the value.
# The session/published predicates mirror the frontend's
# fundMarketStatus/expectedNavDate exactly (incl. its marketOfCode rule:
# 6-digit A, 5-digit HK, alpha US -- JP/KR/TW ISINs count as US there).

def _frontend_market(code) -> Optional[str]:
    c = str(code or "").strip()
    if re.fullmatch(r"\d{6}", c):
        return "a"
    if re.fullmatch(r"\d{5}", c):
        return "hk"
    if re.match(r"[A-Za-z]", c):
        return "us"
    return None


def _market_session(market: str, now_cn: datetime) -> str:
    """Mirror of frontend marketSession (CN wall clock for a/hk, ET for us)."""
    weekday = now_cn.weekday() < 5
    mins = now_cn.hour * 60 + now_cn.minute
    if market == "a":
        if not weekday or now_cn.date() in CN_HOLIDAYS:
            return "closed"
        if mins < 570:
            return "preopen"
        if mins < 690:
            return "trading"
        if mins < 780:
            return "lunch"
        if mins < 900:
            return "trading"
        return "closed"
    if market == "hk":
        if not weekday:
            return "closed"
        if mins < 570:
            return "preopen"
        if mins < 720:
            return "trading"
        if mins < 780:
            return "lunch"
        if mins < 960:
            return "trading"
        return "closed"
    # us: pre 04:00-09:30 ET, trading to the close (13:00 early-close
    # days), post to 20:00, then postext until the next pre-market.
    now_et = now_cn.astimezone(ET_TZ)
    if now_et.date() in US_HOLIDAYS:
        return "closed"
    if now_et.weekday() < 5:
        emins = now_et.hour * 60 + now_et.minute
        close = _us_close_mins(now_et.date())
        if 240 <= emins < 570:
            return "pre"
        if 570 <= emins < close:
            return "trading"
        if close <= emins < 1200:
            return "post"
    return "postext"


def _fund_session(now_cn: datetime, holdings: list,
                  us_holiday: bool, cn_closed: bool) -> str:
    """Mirror of frontend fundMarketStatus session priority:
    trading > pre > post > postext > lunch > preopen > closed."""
    if us_holiday or cn_closed:
        return "closed"
    sessions = {_market_session(m, now_cn)
                for m in {_frontend_market(h.get("code")) for h in holdings} - {None}}
    for s in ("trading", "pre", "post", "postext", "lunch", "preopen"):
        if s in sessions:
            return s
    return "closed"


def _prev_cn_trading_day(d):
    d -= timedelta(days=1)
    while not _is_cn_trading_day(d):
        d -= timedelta(days=1)
    return d


def _expected_nav_date(is_qdii: bool, is_mrf: bool, now_cn: datetime):
    """Mirror of frontend expectedNavDate: QDII/MRF publish T-1, domestic
    same-day; sessionDay is today on weekdays (CN holidays included),
    last trading day on weekends."""
    today = now_cn.date()
    if today.weekday() < 5:
        session_day = today
    else:
        session_day = today
        while not _is_cn_trading_day(session_day):
            session_day -= timedelta(days=1)
    if is_qdii or is_mrf:
        return _prev_cn_trading_day(session_day)
    return session_day


def _anchored_est_navs(nav: dict, est_pct, est_pct_ext, show_ext: bool, *,
                       is_qdii: bool, is_mrf: bool, holdings: list,
                       us_holiday: bool, cn_closed: bool,
                       now_cn: Optional[datetime] = None):
    """(est_nav, est_nav_ext) with the card's anchoring applied.

    Base: latest NAV + move. Re-anchor on prev NAV when the expected
    NAV is already published and the move is that published day's:
    market not live (published&&!live), or US pre-market (narrow
    window: regular change is still yesterday's US session, already
    inside the just-published QDII NAV). Ext: published+live keeps the
    latest-NAV anchor (it covers the session the ext move is measured
    against); published+closed anchors on prev NAV; unpublished
    QDII/MRF anchors on the main estimate (the stale NAV is one
    session behind). Missing prev NAV / main estimate falls back to
    the base anchor, exactly like the old frontend helpers.
    """
    now_cn = now_cn or datetime.now(CN_TZ)
    dwjz, prev = nav.get("dwjz"), nav.get("prev_dwjz")
    est_nav = dwjz * (1 + est_pct / 100) if (dwjz and est_pct is not None) else None
    est_nav_ext = dwjz * (1 + est_pct_ext / 100) if (show_ext and dwjz) else None
    nav_date = nav.get("nav_date")
    published = bool(nav_date) and nav_date >= _expected_nav_date(
        is_qdii, is_mrf, now_cn).isoformat()
    session = _fund_session(now_cn, holdings, us_holiday, cn_closed)
    live = session not in ("closed", "preopen", "lunch")
    if published and (not live or session == "pre") \
            and prev and est_pct is not None:
        est_nav = prev * (1 + est_pct / 100)
    if show_ext and dwjz:
        if published and not live and prev:
            est_nav_ext = prev * (1 + est_pct_ext / 100)
        elif not published and (is_qdii or is_mrf) and est_nav:
            est_nav_ext = est_nav * (1 + est_pct_ext / 100)
    return est_nav, est_nav_ext


def _preopen_no_us(now_cn, holdings: list) -> bool:
    """True on a weekday before 09:30 (Asia/Shanghai) when none of the
    fund's holdings is a US stock: nothing in the fund's markets has
    traded today yet. US holdings are excluded — their overnight session
    (21:30-05:00 Beijing) is the current session and its data is real.
    JP/KR holdings are excluded once their session has started (09:00
    JST/KST = 08:00 Beijing): from 08:00 a JP/KR QDII fund has live
    quotes, so 08:00-09:30 is not pre-open for it. Before 08:00 JP/KR
    have not opened either. Feeder/bond funds (empty holdings) count
    as non-US."""
    if now_cn.weekday() >= 5:
        return False
    mins = now_cn.hour * 60 + now_cn.minute
    if mins >= 570:
        return False
    markets = set()
    for h in holdings:
        m = (h.get("market") or "").strip().upper()
        markets.add(m if m in ("JP", "KR", "TW", "HK", "US", "A")
                    else market_of_holding(h.get("code")))
    if "US" in markets:
        return False
    if mins >= 480 and markets & {"JP", "KR"}:
        return False
    return True


def _cn_closed_no_us(now_cn, holdings: list) -> bool:
    """True on a CN non-trading day (weekend / CN holiday) when none of
    the fund's holdings is a US stock: nothing in the fund's markets
    trades today, so the A/HK quotes Sina replays are Friday's move,
    not a fresh estimate. US holdings are excluded — their Friday
    session (21:30-05:00 Beijing) closed after the last CN session,
    so for a QDII fund it is still the valid estimate of the
    unpublished Friday NAV. Feeder/bond funds (empty holdings) count
    as non-US. Mirrors _preopen_no_us; the card, detail and series
    guards reuse it so card and curve agree."""
    if _is_cn_trading_day(now_cn.date()):
        return False
    return not any(market_of_holding(h.get("code")) == "US" for h in holdings)


def _series_window_start(now_cn: datetime) -> int:
    """Epoch of the current session day's 00:00 (Asia/Shanghai): the
    US session that opened the previous Beijing evening runs past
    midnight, so before 09:30 (and on weekends) the session day is
    the previous weekday — its A/HK segment and tonight's US points
    then stay in one curve instead of being cut at midnight."""
    day = now_cn.replace(hour=0, minute=0, second=0, microsecond=0)
    if not (day.weekday() < 5 and now_cn.hour * 60 + now_cn.minute >= 570):
        day -= timedelta(days=1)
        while day.weekday() >= 5:
            day -= timedelta(days=1)
    return int(day.timestamp())


async def _compute_series(uid):
    """Intraday estimate curve per fund the user watches or holds,
    for the current session day: base curve from holdings' minute
    trends (rotation-refreshed, DB-cached up to TRENDS_TTL),
    downsampled to 5-minute buckets, merged with the fund's own
    minute points after the base tail, plus the live final point.
    Falls back to the legacy est_history snapshots only when neither
    trends nor own points yield anything.

    Two passes: pass 1 computes holdings curves (sync) and collects
    which funds need a feeder-index / bond-proxy fetch; those fetches
    are batched across funds with asyncio.gather instead of awaiting
    one fund at a time inside the loop. Pass 2 assembles each series
    synchronously (no awaits). A per-fund failure yields None (not an
    empty list) so the caller can keep the previous cached curve for
    that fund — see _refresh_series.
    """
    now_cn = datetime.now(CN_TZ)
    us_holiday_today = now_cn.astimezone(ET_TZ).date() in US_HOLIDAYS
    date_str = now_cn.strftime("%Y-%m-%d")  # trends cache key = fetch date
    start_ts = _series_window_start(now_cn)
    with db() as conn:
        # Watchlist union holdings: a holdings-only fund gets its
        # curve too (detail page / holdings view), name from any
        # watchlist row when the user does not watch it themselves.
        fund_rows = conn.execute(
            "SELECT fund_code, fund_name FROM user_funds WHERE user_id=?",
            (uid,)).fetchall()
        held = [r[0] for r in conn.execute(
            "SELECT DISTINCT fund_code FROM user_holdings WHERE user_id=?",
            (uid,)).fetchall()]
        seen = {r["fund_code"] for r in fund_rows}
        extra = [c for c in held if c not in seen]
        if extra:
            marks = ",".join("?" * len(extra))
            names = {r["fund_code"]: r["fund_name"] for r in conn.execute(
                f"SELECT fund_code, fund_name FROM user_funds "
                f"WHERE fund_code IN ({marks})", extra).fetchall()
                if r["fund_name"] and r["fund_name"] != r["fund_code"]}
            fund_rows = list(fund_rows) + [
                {"fund_code": c, "fund_name": names.get(c, c)}
                for c in extra]

    # Holdings per fund in parallel; market map disambiguates US secid
    # prefixes and bare KR local codes from A-share codes.
    async def _inputs(fr):
        code = fr["fund_code"]
        hold = await _singleflight(f"hold:{code}", lambda: fetch_holdings(code))
        mmap = await _singleflight(f"mmap:{code}", lambda: fetch_stock_market_map(code))
        syms = [await holding_quote_symbol(h, mmap) for h in hold["holdings"]]
        try:
            stock_position = await _singleflight(
                f"spos:{code}", lambda: fetch_stock_position(code))
        except Exception:
            stock_position = None
        return code, fr["fund_name"], hold["holdings"], mmap, syms, stock_position

    # Fault-tolerant: one fund's upstream failure must not blank every
    # curve (a 500 here leaves all sparklines empty).
    raw_inputs = await asyncio.gather(
        *[_inputs(fr) for fr in fund_rows], return_exceptions=True)
    per_fund = []
    for fr, res in zip(fund_rows, raw_inputs):
        if isinstance(res, Exception):
            print(f"[history] inputs failed for {fr['fund_code']}: {res!r}")
            per_fund.append((fr["fund_code"], fr["fund_name"], [], None, [], None))
        else:
            per_fund.append(res)
    # One trends fetch per unique holding code across all funds.
    uniq = {}
    for _, _, holdings, mmap, _, _ in per_fund:
        for h in holdings:
            uniq.setdefault(h["code"], (mmap, h.get("name"), h.get("market")))
    fetched = await asyncio.gather(*[
        fetch_holding_trends(c, mmap, date_str, n, mk, stale_ok=True)
        for c, (mmap, n, mk) in uniq.items()],
        return_exceptions=True)
    trends_by_code = {c: (None if isinstance(v, Exception) else v)
                      for c, v in zip(uniq.keys(), fetched)}

    # Pass 1: holdings curves (sync) + which funds need a feeder/bond fetch.
    state = {}
    feeder_codes, bond_codes = [], []
    for code, fund_name, holdings, _, syms, stock_position in per_fund:
        st = {"fund_name": fund_name, "holdings": holdings, "syms": syms,
              "stock_position": stock_position, "pts": None,
              "holdings_curve": False, "terminal": False,
              "skip_fallback": False, "failed": False}
        state[code] = st
        try:
            if _us_holiday_fund(now_cn.astimezone(ET_TZ), holdings):
                # US holiday: no session today — never draw yesterday's
                # session tail (21:30-05:00 Beijing spans midnight) as
                # today's curve.
                st["pts"], st["terminal"] = [], True
                continue
            if _cn_closed_no_us(now_cn, holdings):
                # CN non-trading day (weekend / holiday), no US holdings:
                # no session today — never serve Friday's session
                # (trends / est_history snapshots) as today's curve.
                st["pts"], st["terminal"] = [], True
                continue
            if _preopen_no_us(now_cn, holdings):
                # Weekday pre-open, no US holdings: nothing has traded today.
                # Never serve yesterday's session (trends stale-cache fallback
                # or est_history snapshots) as today's curve.
                st["pts"], st["terminal"] = [], True
                continue
            raw_cov = sum(h["weight"] for h in holdings)
            # Holdings-based curve: the only source whose buckets are raw
            # (uncalibrated) weighted changes. Feeder/bond curves and the
            # est_history fallback already carry their own anchor, so only
            # this path gets the card's beta calibration below.
            pts = _fund_curve(holdings, trends_by_code, start_ts,
                              _residual_pct(raw_cov, stock_position))
            if pts:
                st["pts"], st["holdings_curve"] = pts, True
            elif _is_feeder(fund_name, holdings):
                feeder_codes.append(code)
            else:
                bond_codes.append(code)
        except Exception as e:
            print(f"[history] curve failed for {code}: {e!r}")
            st["failed"] = True

    # Pass 1b: batch the feeder index resolutions + fund-type lookups.
    feeder_idx = {}
    if feeder_codes:
        got = await asyncio.gather(
            *[resolve_fund_index(c) for c in feeder_codes],
            return_exceptions=True)
        feeder_idx = {c: (v if isinstance(v, dict) else None)
                      for c, v in zip(feeder_codes, got)}
    # FTYPE from cache for every fund, upstream only for the
    # no-curve/feeder funds (as before): a bond fund whose holdings
    # trends happen to yield a curve still belongs to the proxy
    # branch when nothing is quotable, so selection cannot be
    # limited to the no-curve funds -- but the series path must not
    # start fetching FTYPE for every equity fund either.
    ftype_codes = sorted(set(bond_codes) | set(feeder_codes))
    bond_ftype = {}
    _all_codes = [code for code, *_ in per_fund]
    if _all_codes:
        _marks = ",".join("?" * len(_all_codes))
        try:
            with db() as conn:
                bond_ftype = {r["fund_code"]: r["ftype"] or ""
                              for r in conn.execute(
                                  f"SELECT fund_code, ftype FROM "
                                  f"fund_type_cache WHERE fund_code IN "
                                  f"({_marks})", _all_codes).fetchall()}
        except Exception:
            bond_ftype = {}
    if ftype_codes:
        got = await asyncio.gather(
            *[fetch_fund_type(c) for c in ftype_codes],
            return_exceptions=True)
        bond_ftype.update({c: (v if isinstance(v, str) else "")
                           for c, v in zip(ftype_codes, got)})

    # Pass 1c: batch the index-trend fetches (feeder secids + bond proxies).
    async def _fetch_tr(secid):
        async with _trends_sem:
            return secid, await fetch_stock_trends(secid, date_str,
                                                   stale_ok=True)

    feeder_secid, bond_proxy, bond_ctx, bond_beta = {}, {}, {}, {}
    trend_secids = set()
    for code in feeder_codes:
        idx = feeder_idx.get(code)
        if idx and idx.get("secid"):
            if idx["secid"].split(".", 1)[0] in ("105", "106", "107") \
                    and us_holiday_today:
                # US index on a US holiday: no session — leave the curve
                # empty and don't fall back to yesterday's est_history
                # snapshots as today's curve.
                state[code]["skip_fallback"] = True
            else:
                feeder_secid[code] = idx["secid"]
                trend_secids.add(idx["secid"])
    for code in ftype_codes:
        if _is_bond_proxy_ftype(bond_ftype.get(code)) and \
                not state[code]["terminal"] and not state[code]["failed"]:
            # Bond fund: curve from its selected proxy's minute
            # trends, same weight-100% machinery as feeder curves,
            # calibrated per bucket in pass 2.
            _bname, _bbench, _bhold = _bond_context(
                code, state[code]["fund_name"])
            bond_ctx[code] = (_bname, _bbench, _bhold)
            bond_proxy[code] = _bond_proxy_for(
                bond_ftype.get(code) or "", _bname, _bbench, _bhold)
            bond_beta[code] = _bond_beta_row(code)
            _ensure_beta(code)
            trend_secids.add(bond_proxy[code][0])
            _fb = _BOND_PROXY_FALLBACK.get(bond_proxy[code][1][2:])
            if _fb:
                trend_secids.add(BOND_PROXY_CATALOG[_fb][0])
    index_trends = {}
    if trend_secids:
        got = await asyncio.gather(
            *[_fetch_tr(s) for s in sorted(trend_secids)],
            return_exceptions=True)
        index_trends = {s: (None if isinstance(v, Exception) else v[1])
                        for s, v in zip(sorted(trend_secids), got)}

    # Live quotes from the same cache /api/estimates reads, for the
    # final curve point (curve end == card estimate by construction).
    # Feeder tracking-index symbols join the same batch so the feeder
    # final point is quote-fresh, not rotation-aged.
    all_symbols = [s for (_, _, _, _, syms, _) in per_fund for s in syms if s]
    all_symbols.extend(BOND_PROXY_SYMBOLS)  # bond-proxy ETF quotes
    for secid in feeder_secid.values():
        isym = _index_quote_symbol(secid)
        if isym:
            all_symbols.append(isym)
    quotes = await fetch_quotes(all_symbols)
    now_ts = int(time.time())
    # Own minute points for the merge (one query for all funds).
    own_by_code = _own_minute_points(
        [code for code, *_ in per_fund], start_ts)

    # TrueNAV 1.3: theme norm change per fund, same top-3 holdings
    # weights as /api/estimates, so the final curve point blends the
    # residual exactly like the card.
    _series_codes = sorted({h["code"] for _, _, holdings, _, _, _ in per_fund
                            for h in holdings if h["code"]})
    with db() as conn:
        _series_main = _stock_main_themes(conn, _series_codes)
    _theme_change = await _theme_blend_changes({
        code: _fund_theme_weights(holdings, _series_main)[:3]
        for code, _, holdings, _, _, _ in per_fund})

    # Pass 2: assemble each fund's series (sync; no awaits).
    series = {}
    for code, st in state.items():
        if st["failed"]:
            series[code] = None
            continue
        if st["terminal"]:
            series[code] = []
            continue
        try:
            holdings, syms = st["holdings"], st["syms"]
            stock_position, fund_name = st["stock_position"], st["fund_name"]
            quoted_w = _quoted_weight(holdings, syms, quotes)
            raw_pts = st["pts"]
            pts = None
            bond_curve = False
            if code in feeder_secid:
                # ETF feeder fund: curve from its tracking index (weight 100%).
                pts = _index_curve(index_trends.get(feeder_secid[code]), start_ts)
            if not pts and code in bond_proxy and quoted_w == 0:
                # Bond base curve: proxy bucket changes, each bucket
                # clamped then alpha(session progress at the bucket)
                # + beta -- the card formula at that minute. Own
                # minute points already carry the calibration and
                # are merged afterwards, never re-transformed.
                _pcode = bond_proxy[code][1][2:]
                pts = _index_curve(
                    index_trends.get(bond_proxy[code][0]), start_ts)
                if not pts and _pcode in _BOND_PROXY_FALLBACK:
                    _pcode = _BOND_PROXY_FALLBACK[_pcode]
                    pts = _index_curve(index_trends.get(
                        BOND_PROXY_CATALOG[_pcode][0]), start_ts)
                if pts:
                    bond_curve = True
                    _brow = bond_beta.get(code)
                    _brow = _brow if _bond_beta_matches(_brow, _pcode) \
                        else None
                    pts = [[ts, round(_apply_bond_beta(
                        _clamp_bond_proxy_change(_pcode, v), _brow,
                        _a_share_session_progress(ts)), 2)]
                        for ts, v in pts]
            if not pts:
                pts = raw_pts
            own = [] if st["skip_fallback"] else \
                (own_by_code.get(code) or [])
            if not pts and not own and not st["skip_fallback"]:
                # Legacy fallback, only when neither the base curve
                # nor own points exist (pre-mechanism behaviour).
                with db() as conn:
                    rows = conn.execute(
                        "SELECT ts, est_change_pct FROM est_history WHERE fund_code=? AND ts>=? ORDER BY ts",
                        (code, start_ts)).fetchall()
                buckets = {}
                for ts, pct in rows:
                    buckets[(ts // 300) * 300] = pct
                pts = [[ts, pct] for ts, pct in sorted(buckets.items())]
            if pts or own:
                # Final point = live estimate from the same quotes/formula as
                # /api/estimates (feeder funds: tracking index latest change).
                feeder_tr = index_trends.get(feeder_secid[code]) if code in feeder_secid else None
                est_pct, coverage = _live_est_pct(
                    holdings, syms, quotes, stock_position,
                    theme_change=_theme_change.get(code))
                feeder_final = False
                if coverage == 0 and _is_feeder(fund_name, holdings):
                    # Batch-quote index change first (minute-fresh,
                    # same source as the recorder's feeder point),
                    # trends latest as fallback.
                    isym = _index_quote_symbol(feeder_secid.get(code))
                    iq = quotes.get(isym) if isym else None
                    chg = iq["change_pct"] if iq and \
                        iq.get("change_pct") is not None else \
                        _index_latest_chg(feeder_tr)
                    if chg is not None:
                        est_pct = chg
                        feeder_final = True
                bond_final = False
                if not feeder_final and code in bond_proxy and quoted_w == 0:
                    # Bond fund final point = card formula on the
                    # proxy quote (clamp + alpha progress + beta),
                    # falling back to the proxy trends latest.
                    _bname, _bbench, _bhold = bond_ctx.get(
                        code, (fund_name, None, None))
                    bond_got = _bond_proxy_estimate(
                        0, bond_ftype.get(code) or "", quotes,
                        _bname, _bbench, bond_beta.get(code),
                        holdings=_bhold)
                    if bond_got is not None:
                        est_pct = bond_got[1]
                        bond_final = True
                    else:
                        _pcode = bond_proxy[code][1][2:]
                        chg = _index_latest_chg(
                            index_trends.get(bond_proxy[code][0]))
                        if chg is None and _pcode in _BOND_PROXY_FALLBACK:
                            _pcode = _BOND_PROXY_FALLBACK[_pcode]
                            chg = _index_latest_chg(index_trends.get(
                                BOND_PROXY_CATALOG[_pcode][0]))
                        if chg is not None:
                            _brow = bond_beta.get(code)
                            _brow = _brow if _bond_beta_matches(
                                _brow, _pcode) else None
                            est_pct = _apply_bond_beta(
                                _clamp_bond_proxy_change(_pcode, chg),
                                _brow, _a_share_session_progress())
                            bond_final = True
                if coverage > 0 and not bond_final:
                    # Holdings-based estimate: same P1 β calibration as the
                    # card (feeder/bond overrides above only fire at
                    # coverage == 0), keeping curve end == card value.
                    _ensure_beta(code)
                    est_pct = _apply_beta(est_pct, _beta_row(code))
                # Same beta calibration on every base bucket, not just
                # the final point: otherwise the mid-curve sits
                # systematically below the card (raw 2.44% vs
                # calibrated 4.11% in the reported case). Own points
                # were recorded already calibrated, so calibration
                # applies to the base only, before the merge.
                if st["holdings_curve"] and not bond_curve and \
                        pts is raw_pts and coverage > 0 and pts:
                    row = _beta_row(code)
                    if row and row.get("alpha") is not None and \
                            row.get("beta") is not None:
                        pts = [[ts, round(_apply_beta(v, row), 2)]
                               for ts, v in pts]
                # Merge: base authoritative, own points only after
                # its last point (strictly greater ts, no dupes);
                # own-only when the base has not landed yet.
                pts = _merge_own_points(pts or [], own, now_ts=now_ts)
                val = round(est_pct, 2)
                if now_ts > pts[-1][0]:
                    pts.append([now_ts, val])
                else:
                    pts[-1] = [pts[-1][0], val]
            series[code] = pts if pts else []
        except Exception as e:
            print(f"[history] curve failed for {code}: {e!r}")
            series[code] = None
    return series


async def _refresh_series(uid):
    gen = _series_gen.get(uid, 0)
    try:
        series = await _compute_series(uid)
        if _series_gen.get(uid, 0) == gen:  # not superseded by a mutation
            # A per-fund failure (None) keeps the previous cached curve
            # for that fund when it is still reasonably fresh (30 min);
            # an older cache must never resurrect yesterday's curve.
            old = _series_cache.get(uid)
            if old is not None and time.time() - old[0] <= 1800:
                for code, pts in series.items():
                    if pts is None and old[1].get(code):
                        series[code] = old[1][code]
            series = {c: (v if v is not None else []) for c, v in series.items()}
            _cache_put(_series_cache, uid, (time.time(), series), 256)
    except Exception as e:
        print(f"[history] background refresh failed for uid {uid}: {e!r}")
    finally:
        if _series_tasks.get(uid) is asyncio.current_task():
            _series_tasks.pop(uid, None)


@app.get("/api/history/today")
async def history_today(session: Optional[str] = Cookie(default=None)):
    uid = current_user_id(session)
    hit = _series_cache.get(uid)
    if hit is not None:
        computed_at, series = hit
        age = time.time() - computed_at
        ttl = _SERIES_TTL if any(
            isinstance(v, list) and len(v) >= 2 for v in series.values()
        ) else _SERIES_EMPTY_TTL
        if age > ttl and uid not in _series_tasks:
            _series_tasks[uid] = asyncio.create_task(_refresh_series(uid))
        # Same stale-while-revalidate as /api/estimates: the cached
        # series is served immediately however old it is; the
        # background refresh above lands within seconds. age_s/stale
        # tell the frontend how old the paint is: past
        # _SERIES_STALE_MAX (120s) the old line still paints
        # immediately, marked 更新中 in the curve corner, and
        # re-pulls every 3s until the fresh series lands.
        # Merge own minute points recorded since the cached series
        # was computed, so the tail is minute-fresh on every poll
        # even before the background recompute lands. Only funds
        # with a painted curve merge: an empty series may be a
        # terminal guard (pre-open / closed day) and must stay empty.
        tails = [pts[-1][0] for pts in series.values()
                 if isinstance(pts, list) and pts]
        if tails:
            # Own points from the session-window start, not from the
            # base tail: a future template tail (15:00 at 10:00) must
            # not hide the own points that fill the real tail.
            own = _own_minute_points(
                [c for c, pts in series.items() if pts],
                _series_window_start(datetime.now(CN_TZ)))
            if any(own.values()):
                merge_now = int(time.time())
                series = {
                    c: (_merge_own_points(pts, own.get(c) or [],
                                          now_ts=merge_now)
                        if pts else pts)
                    for c, pts in series.items()}
        return {"series": series, "age_s": int(age),
                "stale": age > _SERIES_STALE_MAX}
    # Cold cache (restart / first open): never wait on an upstream
    # trends fetch. The background rotation + recorder keep the DB
    # warm, so return today's own minute points immediately (marked
    # stale/更新中) and let the background recompute land the merged
    # base+tail series seconds later; the frontend re-pulls on the
    # stale flag. Own points are cut at today's 00:00 here (not the
    # session-window start) so a pre-open / closed-day cold paint can
    # never replay the previous session as today -- the merged
    # recompute applies the full session guards.
    if uid not in _series_tasks:
        _series_tasks[uid] = asyncio.create_task(_refresh_series(uid))
    now_cn = datetime.now(CN_TZ)
    day_start = int(now_cn.replace(
        hour=0, minute=0, second=0, microsecond=0).timestamp())
    with db() as conn:
        codes = [r[0] for r in conn.execute(
            "SELECT fund_code FROM user_funds WHERE user_id=? "
            "UNION SELECT fund_code FROM user_holdings WHERE user_id=?",
            (uid, uid)).fetchall()]
    series = _own_minute_points(codes, day_start)
    return {"series": series, "age_s": _SERIES_STALE_MAX + 1,
            "stale": True}


# ---------------------------------------------------------------- rankings
# 排行榜 data: Eastmoney rankhandler (full-market period returns, QDII list),
# holdings (QDII US share), lsjz NAV history + dividends, pingzhongdata
# fallback (volatility board, pooled from the returns boards' per-period
# top-30 union since v1.2.0).
RANK_REF = "https://fund.eastmoney.com/data/fundranking.html"
RETURNS_TTL = 12 * 3600     # full-market returns dataset
QDII_US_TTL = 7 * 86400     # holdings are quarterly disclosures
VOL_TTL = 24 * 3600         # NAV-based volatility (returns-top pool)
PERIOD_FIELDS = {"daily": "daily", "1w": "w1", "1m": "m1", "3m": "m3",
                 "6m": "m6", "1y": "y1", "ytd": "ytd"}


def _fnum(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def parse_rank_rows(text: str) -> list:
    rows = []
    for m in re.finditer(r'"(\d{6},[^"]+)"', text):
        f = m.group(1).split(",")
        if len(f) < 16:
            continue
        rows.append({
            "code": f[0], "name": f[1], "date": f[3], "nav": _fnum(f[4]),
            "daily": _fnum(f[6]), "w1": _fnum(f[7]), "m1": _fnum(f[8]),
            "m3": _fnum(f[9]), "m6": _fnum(f[10]), "y1": _fnum(f[11]), "ytd": _fnum(f[14]),
        })
    return rows


def rank_cache_get(key: str):
    with db() as conn:
        row = conn.execute("SELECT payload, fetched_at FROM rank_cache WHERE key=?", (key,)).fetchone()
    if not row:
        return None, None
    return json.loads(row["payload"]), row["fetched_at"]


def rank_cache_set(key: str, payload: dict):
    with db() as conn:
        conn.execute(
            "INSERT INTO rank_cache(key, payload, fetched_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET payload=excluded.payload, fetched_at=excluded.fetched_at",
            (key, json.dumps(payload, ensure_ascii=False), payload["updated_at"]),
        )


def _cache_fresh(fetched_at, ttl: int) -> bool:
    try:
        dt = datetime.fromisoformat(fetched_at)
        return (datetime.now(timezone.utc) - dt).total_seconds() < ttl
    except Exception:
        return False


RANK_CATS = {"all", "gp", "hh", "zq", "zs", "qdii", "fof"}


async def fetch_returns_all(ft: str = "all") -> list:
    """Full rankhandler dataset for one fund category (ft=all/gp/hh/zq/zs/
    qdii/fof). Page count comes from the response's allRecords (5000 rows
    per page); parse in a thread so the event loop stays responsive. Each
    page is retried once; a failed later page is skipped (partial board)
    instead of failing the whole fetch -- page 1 failing still raises."""
    async def one_page(page):
        for _ in range(2):
            try:
                resp = await upstream_get(
                    f"https://fund.eastmoney.com/data/rankhandler.aspx?op=ph&dt=kf&ft={ft}&rs=&gs=0"
                    f"&sc=zzf&st=desc&sd=&ed=&qdii=&tabSubtype=,,,,,&pi={page}&pn=5000&dx=1&v=0.123456",
                    referer=RANK_REF, timeout=60,
                )
                return resp.text
            except Exception:
                continue
        return None

    first = await one_page(1)
    if not first:
        raise ValueError("empty rank data")
    m = re.search(r"allRecords:(\d+)", first)
    total = int(m.group(1)) if m else 5000
    pages = max(1, math.ceil(total / 5000))
    texts = [first]
    if pages > 1:
        rest = await asyncio.gather(*(one_page(p) for p in range(2, pages + 1)))
        lost = [p for p, t in zip(range(2, pages + 1), rest) if not t]
        if lost:
            print(f"[rank] {ft}: pages {lost} failed, serving partial board", flush=True)
        texts += [t for t in rest if t]
    rows = []
    for t in texts:
        rows += await asyncio.to_thread(parse_rank_rows, t)
    if not rows:
        raise ValueError("empty rank data")
    return rows


async def fetch_qdii_rows() -> list:
    # Single page: one retry, then the stale-cache/202 path in
    # _board_payload takes over (same as the returns board).
    for _ in range(2):
        try:
            resp = await upstream_get(
                "https://fund.eastmoney.com/data/rankhandler.aspx?op=ph&dt=kf&ft=qdii&rs=&gs=0"
                "&sc=zzf&st=desc&sd=&ed=&qdii=&tabSubtype=,,,,,&pi=1&pn=500&dx=1&v=0.123456",
                referer=RANK_REF, timeout=30,
            )
            rows = parse_rank_rows(resp.text)
            if rows:
                return rows
        except Exception:
            continue
    raise ValueError("empty qdii data")


def market_of_holding(code: str) -> str:
    """Mirror of frontend marketOfHolding: A / HK / US / JP / TW / KR / OTHER.

    7-digit numeric codes are bonds (bank-market / exchange bonds such as
    2600002), not stocks: label them 债券 instead of OTHER (display only;
    the US checks elsewhere compare =="US", unaffected).

    NOTE: alpha ticker -> US here is only a rough guess; QDII US-share ranking
    must use is_us_holding() with the pingzhongdata market-prefix map instead.
    """
    c = (code or "").strip().upper()
    if re.fullmatch(r"\d{6}", c):
        return "A"
    if re.fullmatch(r"\d{7}", c):
        return "债券"
    if re.fullmatch(r"\d{5}", c):
        return "HK"
    if re.fullmatch(r"[A-Z]{2}[A-Z0-9]{9}\d", c):
        return {"JP": "JP", "TW": "TW", "KR": "KR", "HK": "HK", "US": "US", "CN": "A"}.get(c[:2], "OTHER")
    if re.fullmatch(r"[A-Z][A-Z.\-]*", c):
        return "US"
    return "OTHER"


async def fetch_pingzhong_text(code: str) -> str:
    resp = await upstream_get(
        f"https://fund.eastmoney.com/pingzhongdata/{code}.js",
        referer="https://fund.eastmoney.com/", timeout=30,
    )
    return resp.text


def parse_stock_market_map(text: str) -> dict:
    """ticker(upper) -> Eastmoney market prefix from pingzhongdata stockCodesNew.

    Entries look like "105.NVDA" (US), "116.00883" (HK), "0.300308"/"1.600519" (A);
    non-US/HK/A listings (e.g. India NSE tickers "ICICIBC") have no numeric prefix.
    """
    m = re.search(r"stockCodesNew\s*=\s*(\[[^\]]*\])", text)
    if not m:
        return {}
    try:
        entries = json.loads(m.group(1))
    except Exception:
        return {}
    out = {}
    for e in entries:
        e = str(e).strip()
        pm = re.match(r"^(\d+)\.(.+)$", e)
        if pm:
            out[pm.group(2).strip().upper()] = pm.group(1)
        elif e:
            out[e.upper()] = None
    return out


def _market_map_db_row(code: str):
    """(map, fetched_at) from fund_market_map_cache, or None. The map
    used to live only in memory: every restart cold-missed all ~318
    tracked funds against the em_pingzhong budget (30/min), so the
    quote/trends warm first cycle took ~13 minutes and own minute
    points gapped (2026-12-22). Persisted like holdings_cache."""
    try:
        with db() as conn:
            row = conn.execute(
                "SELECT map_json, fetched_at FROM fund_market_map_cache "
                "WHERE fund_code=?", (code,)).fetchone()
    except Exception:
        return None
    if not row:
        return None
    try:
        return json.loads(row["map_json"]), row["fetched_at"]
    except Exception:
        return None


def _market_map_db_put(code: str, mmap: dict) -> None:
    if not mmap:
        return  # empty parse (bond funds etc.): memory-only, as before
    try:
        with db() as conn:
            conn.execute(
                "INSERT INTO fund_market_map_cache(fund_code, map_json, "
                "fetched_at) VALUES(?,?,?) ON CONFLICT(fund_code) DO "
                "UPDATE SET map_json=excluded.map_json, "
                "fetched_at=excluded.fetched_at",
                (code, json.dumps(mmap, ensure_ascii=False), time.time()))
    except Exception:
        pass


async def fetch_stock_market_map(code: str, refresh: bool = False):
    """Market-prefix map for one fund; None if pingzhongdata fetch fails
    twice and nothing is cached. Memory + DB cache, 24h fresh; a stale
    cached map is served immediately and refreshed in the background
    (quarterly disclosures -- stale beats a budget-queued wait).
    `refresh=True` (background filler only) forces the upstream fetch."""
    hit = _market_map_cache.get(code)
    if hit and time.time() - hit[1] < HOLDINGS_TTL and not refresh:
        return hit[0]
    stale = hit[0] if hit else None
    if stale is None:
        row = _market_map_db_row(code)
        if row:
            stale, fetched_at = row
            _cache_put(_market_map_cache, code, (stale, fetched_at), 1024)
            if time.time() - fetched_at < HOLDINGS_TTL and not refresh:
                return stale
    if stale is not None and not refresh:
        _schedule_warm_fill([code])
        return stale
    for _ in range(2):
        try:
            mmap = parse_stock_market_map(await fetch_pingzhong_text(code))
            _cache_put(_market_map_cache, code, (mmap, time.time()), 1024)
            _market_map_db_put(code, mmap)
            return mmap
        except Exception:
            continue
    return stale


def parse_stock_position(text: str) -> Optional[float]:
    """Latest 股票占净比 (%) from pingzhongdata Data_assetAllocation
    (quarterly series; verified 2026-11-23: 024481 -> 84.55 at 2026-09-30).
    None when absent/unparseable."""
    m = re.search(r"Data_assetAllocation\s*=\s*(\{.*?\});", text, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
        for s in data.get("series", []):
            if s.get("name") == "股票占净比":
                vals = [v for v in s.get("data", []) if isinstance(v, (int, float))]
                return float(vals[-1]) if vals else None
    except Exception:
        return None
    return None


async def fetch_stock_position(code: str) -> Optional[float]:
    """Fund's total stock position (% of NAV) from the latest quarterly
    asset-allocation disclosure. DB-cached 24h (same cadence as holdings);
    failures cached as NULL and retried after a day. None -> caller falls
    back to the old no-fill estimate; never raises."""
    with db() as conn:
        row = conn.execute(
            "SELECT stock_pct, fetched_at FROM fund_stock_position WHERE fund_code=?",
            (code,)).fetchone()
    if row and time.time() - row["fetched_at"] < HOLDINGS_TTL:
        return row["stock_pct"]
    pct = None
    try:
        pct = parse_stock_position(await fetch_pingzhong_text(code))
    except Exception:
        pct = None
    if pct is None and FUYAO_ENABLED:
        # pingzhongdata failed/absent -> fuyao fallback (v1.4.7)
        pct = await fetch_stock_position_fuyao(code)
    if pct is None and row and row["stock_pct"] is not None:
        return row["stock_pct"]  # keep last known value on upstream failure
    with db() as conn:
        conn.execute(
            "INSERT INTO fund_stock_position(fund_code, stock_pct, fetched_at) VALUES(?,?,?) "
            "ON CONFLICT(fund_code) DO UPDATE SET stock_pct=excluded.stock_pct, "
            "fetched_at=excluded.fetched_at",
            (code, pct, time.time()))
    return pct


# ---------------------------------------------------------------- P1 β calibration
# Per-fund regression of official daily NAV change on the holdings-based
# estimate (top-10 + P0 residual fill) over the last 60 NAV days:
# actual = α + β·est. Live estimates are corrected as α + β·est_raw to
# absorb manager trading / weight drift since the last disclosure.
# Holdings are the CURRENT disclosed top-10 applied to the whole window
# (same look-ahead limitation as tools/backtest.py). Money/MRF and
# feeder funds are skipped (their estimates have other anchors); a row
# with n=0 is still stored as a negative cache. Bond / 指数型-固收
# funds fit their own alpha/beta against the selected bond-ETF proxy
# into fund_bond_beta (2026-12-18, see _compute_bond_beta) and keep
# the fund_beta n=0 negative cache. P4 credibility tiers come from
# the stored MAE (calibrated when available, else raw).
BETA_WINDOW = 60        # NAV days per regression
# Drift monitor v1 (2026-12-03): window = the beta backtest
# window (60 NAV days, not 30 — see drift_rows).
DRIFT_WINDOW_DAYS = BETA_WINDOW
BETA_MIN_N = 20         # minimum pairs to calibrate
BETA_TTL = 86400        # recompute at most once a day per fund
# kline 并发 5 在登记表 em_kline_his 一行，upstream_get 统一放行。
_beta_tasks: dict = {}  # fund_code -> asyncio.Task running compute_fund_beta
_beta_fail_at: dict = {}  # fund_code -> last compute failure ts (600s backoff)
_BETA_BACKFILL_BATCH = 60    # expired funds per backfill round
_BETA_BACKFILL_CONC = 2      # concurrent computes (pure background)
_BETA_BACKFILL_PAUSE = 5     # seconds between batches while expired remain
_BETA_BACKFILL_IDLE = 3600   # recheck cadence when nothing is expired
_BETA_BACKFILL_BACKOFF_SLEEP = 300  # all remaining expired are in 600s backoff


async def fetch_nav_history(code: str, days: int = BETA_WINDOW) -> list:
    """[(date, jzzzl)] newest first from lsjz (20 rows/page, max 6 pages)."""
    rows = []
    page = 1
    try:
        while len(rows) < days and page <= 6:
            resp = await upstream_get(
                f"https://api.fund.eastmoney.com/f10/lsjz?fundCode={code}"
                f"&pageIndex={page}&pageSize=20",
                referer=f"https://fund.eastmoney.com/f10/jjjz_{code}.html",
            )
            items = resp.json()["Data"]["LSJZList"]
            if not items:
                break
            for it in items:
                try:
                    rows.append((it["FSRQ"], float(it["JZZZL"] or 0)))
                except (TypeError, ValueError, KeyError):
                    continue
            page += 1
    except Exception:
        if rows:
            return rows[:days]  # partial lsjz history beats a source switch
        if FUYAO_ENABLED:
            # lsjz fully down -> fuyao fallback (v1.4.7)
            return await fetch_nav_history_fuyao(code, days)
        raise
    return rows[:days]


async def _fetch_yahoo_daily_closes(secid: str, days: int = 240) -> dict:
    """{date: close} daily closes from the Yahoo Finance chart API (1d)
    as the fallback when the Eastmoney kline fails and fuyao has no
    coverage (HK/US/JP/KR/TW -- fuyao is A-share only). Prefers
    split/div-adjusted closes when Yahoo reports them (closest to EM
    forward-adjusted fqt=1); dates are the market-local calendar day.
    {} on any failure (caller keeps the stale cache)."""
    symbol = _yahoo_symbol(secid)
    if not symbol:
        return {}
    prefix = secid.split(".", 1)[0]
    if prefix == "116":
        tz = ZoneInfo("Asia/Hong_Kong")
    elif prefix in ("105", "106", "107"):
        tz = ET_TZ
    else:
        tz = CN_TZ
    rng = "2y" if days > 300 else "1y"
    result = None
    for host in ("query1", "query2"):
        try:
            resp = await upstream_get(
                f"https://{host}.finance.yahoo.com/v8/finance/chart/{symbol}"
                f"?interval=1d&range={rng}",
                timeout=15)
            found = (resp.json().get("chart") or {}).get("result")
            if found:
                result = found[0]
                break
        except Exception:
            continue
    if not result:
        return {}
    timestamps = result.get("timestamp") or []
    quote = ((result.get("indicators") or {}).get("quote") or [{}])[0]
    closes = quote.get("close") or []
    adj = ((result.get("indicators") or {}).get("adjclose") or [{}])[0].get("adjclose") or []
    series = adj if len(adj) == len(timestamps) else closes
    out, last = {}, None
    for ts, close in zip(timestamps, series):
        c = _fnum(close)
        if c is None:
            if last is None:
                continue
            c = last
        last = c
        if c <= 0:
            continue
        out[datetime.fromtimestamp(int(ts), tz=tz).strftime("%Y-%m-%d")] = c
    if len(out) < 2:
        return {}
    print(f"[kline] {secid} via yahoo", flush=True)
    return out


# ---- Market page: US (VXN + Nasdaq-100), 2026-12-02 ----
_MARKET_US_TTL = 3600  # daily lines change once a day; 1h is plenty
_MARKET_US_CACHE = {"payload": None, "fetched_at": 0.0}
_MARKET_US_SEED = BASE_DIR / "data" / "market_us_seed.json"


def _market_us_load_series():
    """(dates, vxn, ndx) of 1y daily closes from market_us_series;
    seeds from the bundled Yahoo series (2025-12-02 to 2026-12-01) when
    the table is empty. Sync: call via to_thread."""
    with db() as conn:
        rows = conn.execute(
            "SELECT date, vxn, ndx FROM market_us_series ORDER BY date").fetchall()
        if not rows:
            try:
                seed = json.loads(_MARKET_US_SEED.read_text())
            except Exception:
                seed = []
            if seed:
                conn.executemany(
                    "INSERT OR IGNORE INTO market_us_series(date, vxn, ndx) VALUES(?,?,?)",
                    [(r["date"], float(r["vxn"]), float(r["ndx"])) for r in seed])
                rows = conn.execute(
                    "SELECT date, vxn, ndx FROM market_us_series ORDER BY date").fetchall()
    return [r[0] for r in rows], [float(r[1]) for r in rows], [float(r[2]) for r in rows]


async def _market_us_refresh_series(dates, vxn, ndx):
    """Best-effort refresh: fetch both Yahoo 1y series and upsert.
    Returns (dates, vxn, ndx, fresh): fresh is False when Yahoo failed
    and the stored series is served stale. Any failure keeps the stored
    series."""
    try:
        fresh_v = await _fetch_yahoo_index_daily("^VXN")
        fresh_n = await _fetch_yahoo_index_daily("^NDX")
        if len(fresh_v) < 2 or len(fresh_n) < 2:
            return dates, vxn, ndx, False
    except Exception:
        return dates, vxn, ndx, False
    merged = dict(zip(dates, zip(vxn, ndx)))
    for d in sorted(set(fresh_v) & set(fresh_n)):
        merged[d] = (fresh_v[d], fresh_n[d])
    items = sorted(merged.items())

    def _upsert():
        with db() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO market_us_series(date, vxn, ndx) VALUES(?,?,?)",
                [(d, a, b) for d, (a, b) in items])

    await asyncio.to_thread(_upsert)
    return ([d for d, _ in items], [a for _, (a, _) in items],
            [b for _, (_, b) in items], True)


def _market_us_build_payload(vxn: dict, ndx: dict) -> dict:
    """Payload from {date: close} dicts. Raises ValueError when either
    series is too short."""
    if len(vxn) < 2 or len(ndx) < 2:
        raise ValueError("yahoo index series too short")
    vxn_p = _market_us_series_payload(vxn)
    ndx_p = _market_us_series_payload(ndx)
    return {
        "as_of": max(vxn_p["date"], ndx_p["date"]),
        "vxn": vxn_p, "ndx": ndx_p,
        "band": _vxn_band(vxn_p["latest"]),
        "bands": _VXN_BANDS,
    }

_VXN_BANDS = [
    {"key": "calm", "label": "平静", "range": "20 以下",
     "advice": "正常做，趋势健康时拿着就行"},
    {"key": "tense", "label": "紧张", "range": "20–30",
     "advice": "收紧仓位，别追科技热门股"},
    {"key": "panic", "label": "恐慌", "range": "30–40",
     "advice": "别割肉，分批看机会，等企稳再动手"},
    {"key": "extreme", "label": "极度恐慌", "range": "40 以上",
     "advice": "极端恐慌区，止跌企稳后再分批，别一把梭"},
]


def _vxn_band(v: Optional[float]) -> Optional[dict]:
    """VXN band (2026-12-02, Tristan): <20 calm, 20-30 tense, 30-40
    panic, >=40 extreme panic. Advice is guidance, not a signal."""
    if v is None:
        return None
    if v < 20:
        return _VXN_BANDS[0]
    if v < 30:
        return _VXN_BANDS[1]
    if v < 40:
        return _VXN_BANDS[2]
    return _VXN_BANDS[3]


async def _fetch_yahoo_index_daily(symbol: str) -> dict:
    """{date: close} 1y daily closes for a Yahoo index symbol (^VXN,
    ^NDX) via the chart API. The close series itself is authoritative:
    Yahoo meta fields are unreliable for indices (2026-12-02 live check:
    ^VXN regularMarketPrice 33.34 / chartPreviousClose 22.06 while the
    series closed 27.26 on 12-01). {} on any failure."""
    result = None
    for host in ("query1", "query2"):
        try:
            resp = await upstream_get(
                f"https://{host}.finance.yahoo.com/v8/finance/chart/{symbol}"
                "?range=1y&interval=1d", timeout=15)
            found = (resp.json().get("chart") or {}).get("result")
            if found:
                result = found[0]
                break
        except Exception:
            continue
    if not result:
        return {}
    timestamps = result.get("timestamp") or []
    quote = ((result.get("indicators") or {}).get("quote") or [{}])[0]
    closes = quote.get("close") or []
    out, last = {}, None
    for ts, close in zip(timestamps, closes):
        c = _fnum(close)
        if c is None:
            if last is None:
                continue
            c = last
        last = c
        if c <= 0:
            continue
        out[datetime.fromtimestamp(int(ts), tz=ET_TZ).strftime("%Y-%m-%d")] = c
    if len(out) < 2:
        return {}
    return out


def _market_us_series_payload(series: dict) -> dict:
    dates = sorted(series)
    closes = [series[d] for d in dates]
    latest, prev = closes[-1], closes[-2]
    return {
        "dates": dates, "closes": closes,
        "latest": latest, "prev": prev,
        "change_pct": round((latest - prev) / prev * 100, 2) if prev else None,
        "date": dates[-1],
    }


async def _market_us_payload() -> tuple:
    """(payload, stale) for /api/market/us. Global cache, 1h TTL; the
    1y series is persisted in market_us_series (seeded from the bundled
    Yahoo series), so a restart never leaves the page empty: on fetch
    failure the last stored series is served stale, and 503 only when
    nothing was ever stored. Never triggers a cold compute."""
    now = time.time()
    hit = _MARKET_US_CACHE
    if hit["payload"] is not None and now - hit["fetched_at"] < _MARKET_US_TTL:
        return hit["payload"], False
    try:
        dates, v, n = await asyncio.to_thread(_market_us_load_series)
        dates, v, n, fresh = await _market_us_refresh_series(dates, v, n)
        payload = _market_us_build_payload(dict(zip(dates, v)), dict(zip(dates, n)))
        if fresh:
            # Only verified-fresh payloads enter the memory cache; a stale
            # serve must not be re-reported as fresh within the TTL.
            hit["payload"] = payload
            hit["fetched_at"] = now
        return payload, not fresh
    except Exception:
        if hit["payload"] is not None:
            return hit["payload"], True
        try:
            dates, v, n = await asyncio.to_thread(_market_us_load_series)
            payload = _market_us_build_payload(dict(zip(dates, v)), dict(zip(dates, n)))
            return payload, True
        except Exception:
            pass
        raise HTTPException(503, "美股行情暂不可用，请稍后重试")


# ---- Market page: CN (VolumeTide 量潮模型), 2026-12-02; V1.1 2026-12-03 ----
# A-share total-market turnover (SH + SZ) interval forecast. Method A:
# log-turnover trend regression (trailing 120d) + AR(1); method B: 20-day
# MA slope extrapolation. V1.1 (ChatGPT P0, strict rolling backtest):
#  1. dynamic weights: mixed = w*A + (1-w)*B, w from inverse 1-step MAE
#     over the trailing 40 origins, recomputed when the ISO week of the
#     last data date changes, clamped to [0.2, 0.8]; 1-day and 5-day
#     weights are tracked separately;
#  2. state correction: point *= (1 + lam*(MA5/MA20 - 1)), lam from a
#     through-origin OLS of (actual/base - 1) on (MA5/MA20 - 1) over the
#     trailing 120 origins, fitted on the 50/50 base, clamped [0, 1.5];
#     1-day and 5-day lambdas are tracked separately;
#  3. intervals: asymmetric rolling quantiles [q10, q90] of the trailing
#     120 signed errors (numpy 'linear' interpolation), 1-day and 5-day
#     separately. The mixed band is calibrated on the 50/50 uncorrected
#     mixed forecast's errors; A/B bands on their own errors.
# The backtest row is the 120-trading-day rolling coverage of the mixed
# forecast computed by the same pass (no hardcoded numbers). Pure stdlib:
# no numpy/pandas in this service (requirements are fastapi/uvicorn/httpx
# only). The 524-day seed series (2024-10-08 to 2026-12-01) is Baostock
# sh.000001 + sz.399106 daily amounts, verified against 3 checkpoints;
# daily appends come from the Eastmoney kline API.
# Notes: h=1 uses the 1-day weights/lambda/quantiles, h>=2 uses the 5-day
# ones (approximation: the 5-day calibration is for the 5-day mean, not
# for each horizon). 5-day errors enter calibration only once their
# 5-day window is fully inside the series, so the live origin is strictly
# real-time while historical origins reproduce the backtest.
_MARKET_CN_TTL = 3600  # series changes once a day after close; 1h is plenty
_MARKET_CN_CACHE = {"payload": None, "fetched_at": 0.0}
_MARKET_CN_SEED = BASE_DIR / "data" / "market_cn_turnover_seed.json"
_MARKET_CN_MIN_ROWS = 270  # 120 (fit) + 120 (backtest) + 30 (past window)
_MARKET_CN_SHOW_PAST = 10  # chart shows the last 10 trading days + 5 forecast
_VT_W_WINDOW = 40    # origins for the inverse-MAE dynamic weights
_VT_Q_WINDOW = 120   # origins for the quantile calibration
_VT_LAM_WINDOW = 120  # origins for the lambda fit
_VT_MAE_WINDOW = 60  # origins for the MAE baseline (V0 comparison only)


def _vt_ols(xs, ys):
    n = len(xs)
    sx = sum(xs)
    sy = sum(ys)
    sxx = sum(x * x for x in xs)
    sxy = sum(x * y for x, y in zip(xs, ys))
    den = n * sxx - sx * sx
    b1 = (n * sxy - sx * sy) / den if den else 0.0
    return (sy - b1 * sx) / n, b1


def _vt_fit_A(hist):
    """(n, b0, b1, rho, resid_last) of the log-trend + AR(1) fit on hist."""
    n = len(hist)
    ly = [math.log(v) for v in hist]
    b0, b1 = _vt_ols(list(range(n)), ly)
    resid = [ly[i] - (b0 + b1 * i) for i in range(n)]
    den = sum(r * r for r in resid[:-1])
    rho = sum(resid[i + 1] * resid[i] for i in range(n - 1)) / den if den > 0 else 0.0
    rho = max(-0.95, min(0.95, rho))
    return n, b0, b1, rho, resid[-1]


def _vt_A_from_fit(fit, h=1):
    n, b0, b1, rho, rlast = fit
    return math.exp(b0 + b1 * (n - 1 + h) + (rho ** h) * rlast)


def _vt_forecast_A(hist, h=1):
    """hist: trailing 120 values ending the day before target."""
    return _vt_A_from_fit(_vt_fit_A(hist), h)


def _vt_ma20(hist):
    out, s = [], sum(hist[:20])
    out.append(s / 20)
    for i in range(20, len(hist)):
        s += hist[i] - hist[i - 20]
        out.append(s / 20)
    return out


def _vt_fit_B(hist):
    """(last_ma20, slope) of the 20-day MA slope fit on hist."""
    ma = _vt_ma20(hist)
    last20 = ma[-20:]
    _, b1 = _vt_ols(list(range(20)), last20)
    return last20[-1], b1


def _vt_B_from_fit(fit, h=1):
    last_ma, slope = fit
    return last_ma + slope * h


def _vt_forecast_B(hist, h=1):
    """20-day MA slope extrapolation: OLS slope of last 20 MA20 values."""
    return _vt_B_from_fit(_vt_fit_B(hist), h)


def _vt_quantile(sorted_vals, q):
    """Linear-interpolation quantile (numpy 'linear') of an already-sorted
    list; 0.0 when empty."""
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if n == 1:
        return float(sorted_vals[0])
    pos = q * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - lo
    return float(sorted_vals[lo]) * (1.0 - frac) + float(sorted_vals[hi]) * frac


def _vt_inv_mae_weight(ea, eb):
    """Weight of method A from inverse MAE over recent 1-step errors,
    clamped to [0.2, 0.8]; 0.5 when either side has no usable error."""
    def _mae(e):
        return sum(abs(x) for x in e) / len(e) if e else 0.0
    ma, mb = _mae(ea), _mae(eb)
    if ma <= 0 or mb <= 0:
        return 0.5
    wa = (1.0 / ma) / (1.0 / ma + 1.0 / mb)
    return min(0.8, max(0.2, wa))


def _vt_fit_lambda(pairs):
    """Through-origin OLS slope of (actual/base - 1) on (MA5/MA20 - 1),
    clamped to [0, 1.5]; 0.0 when the state never moves."""
    num = den = 0.0
    for st, rel in pairs:
        num += st * rel
        den += st * st
    if den <= 0:
        return 0.0
    return min(1.5, max(0.0, num / den))


def _vt_roll(dates, values, use_weights=True, use_correction=True,
             use_quantile=True):
    """Single rolling pass over the turnover series (pure stdlib).

    For each origin b (120 <= b <= n) the forecast uses only values[:b];
    5-day errors enter calibration only once their 5-day window is fully
    inside the series, so the live origin (b == n) is strictly real-time
    while historical origins reproduce the backtest. Flags select the
    V1.1 pieces (all on = COMBO; all off = V0 baseline) for testing.

    Returns {"past", "fut", "mae", "history", "live"}:
      past: 1-day bands (lo, mid, hi) per method for the last 30 origins
      fut: per-horizon bands (lo, mid, hi) per method for h=1..5 at the
        live origin; h=1 uses the 1-day weights/lambda/quantiles, h>=2
        the 5-day ones
      mae: trailing-120 1-step MAE per method (A/B/50-50 mixed)
      history: per-origin mixed-forecast records for backtest windows
      live: weights and lambdas at the live origin
    """
    n = len(values)
    y = values
    e1A, e1B, e5A, e5B = [], [], [], []
    eA1, eA5, eB1, eB5 = [], [], [], []
    eM1_v0, eM5_v0 = [], []
    z1, z5 = [], []
    w1 = w5 = 0.5
    lam1 = lam5 = 0.0
    prev_wk = None
    store = {}
    past = []
    history = []
    live_fit = None

    def _band(point, errs):
        s = sorted(errs[-_VT_Q_WINDOW:])
        q10 = _vt_quantile(s, 0.10)
        q90 = _vt_quantile(s, 0.90)
        return (point + min(q10, 0.0), point, point + max(q90, 0.0))

    def _mae_band(point, errs, mult=1.0):
        tail = errs[-_VT_MAE_WINDOW:]
        if not tail:
            return (point, point, point)
        m = sum(abs(e) for e in tail) / len(tail)
        return (point - m * mult, point, point + m * mult)

    for b in range(120, n + 1):
        hist = y[b - 120:b]
        fa_fit = _vt_fit_A(hist)
        fb_fit = _vt_fit_B(hist)
        fa1 = _vt_A_from_fit(fa_fit, 1)
        fb1 = _vt_B_from_fit(fb_fit, 1)
        fa5 = sum(_vt_A_from_fit(fa_fit, h) for h in range(1, 6)) / 5.0
        fb5 = sum(_vt_B_from_fit(fb_fit, h) for h in range(1, 6)) / 5.0
        st_b = sum(y[b - 5:b]) / 5.0 / (sum(y[b - 20:b]) / 20.0) - 1.0
        if b - 1 in store:
            p = store[b - 1]
            e1A.append(y[b - 1] - p["fa1"])
            e1B.append(y[b - 1] - p["fb1"])
            eA1.append(y[b - 1] - p["fa1"])
            eB1.append(y[b - 1] - p["fb1"])
            eM1_v0.append(y[b - 1] - p["base5050_1"])
            z1.append((p["st"], y[b - 1] / p["base5050_1"] - 1.0))
            if b + 4 <= n:  # 5-day window of origin b-1 is complete
                a5 = sum(y[b - 1:b + 4]) / 5.0
                e5A.append(a5 - p["fa5"])
                e5B.append(a5 - p["fb5"])
                eA5.append(a5 - p["fa5"])
                eB5.append(a5 - p["fb5"])
                eM5_v0.append(a5 - p["base5050_5"])
                z5.append((p["st"], a5 / p["base5050_5"] - 1.0))
        wk = datetime.strptime(dates[b - 1], "%Y-%m-%d").date().isocalendar()[:2]
        if use_weights and wk != prev_wk:
            w1 = _vt_inv_mae_weight(e1A[-_VT_W_WINDOW:], e1B[-_VT_W_WINDOW:])
            w5 = _vt_inv_mae_weight(e5A[-_VT_W_WINDOW:], e5B[-_VT_W_WINDOW:])
            prev_wk = wk
        if use_correction:
            lam1 = _vt_fit_lambda(z1[-_VT_LAM_WINDOW:])
            lam5 = _vt_fit_lambda(z5[-_VT_LAM_WINDOW:])
        base1 = w1 * fa1 + (1 - w1) * fb1
        base5 = w5 * fa5 + (1 - w5) * fb5
        base5050_1 = 0.5 * fa1 + 0.5 * fb1
        base5050_5 = 0.5 * fa5 + 0.5 * fb5
        point1 = base1 * (1.0 + lam1 * st_b)
        point5 = base5 * (1.0 + lam5 * st_b)
        if use_quantile:
            band1 = {"A": _band(fa1, eA1), "B": _band(fb1, eB1),
                     "M": _band(point1, eM1_v0)}
            band5 = {"A": _band(fa5, eA5), "B": _band(fb5, eB5),
                     "M": _band(point5, eM5_v0)}
        else:
            r5 = math.sqrt(5)
            band1 = {"A": _mae_band(fa1, eA1), "B": _mae_band(fb1, eB1),
                     "M": _mae_band(point1, eM1_v0)}
            band5 = {"A": _mae_band(fa5, eA5, r5), "B": _mae_band(fb5, eB5, r5),
                     "M": _mae_band(point5, eM5_v0, r5)}
        store[b] = {"fa1": fa1, "fb1": fb1, "fa5": fa5, "fb5": fb5,
                    "base1": base1, "base5": base5,
                    "point1": point1, "point5": point5, "st": st_b,
                    "base5050_1": base5050_1, "base5050_5": base5050_5}
        if b == n:
            live_fit = (fa_fit, fb_fit, st_b)
        else:
            if b >= n - 30:
                past.append(band1)
            history.append({
                "date": dates[b], "point1": point1, "point5": point5,
                "lo1": band1["M"][0], "hi1": band1["M"][2],
                "lo5": band5["M"][0], "hi5": band5["M"][2],
                "actual": y[b], "prev": y[b - 1],
                "actual5": sum(y[b:b + 5]) / 5.0 if b + 5 <= n else None,
            })
    fa_fit, fb_fit, st_n = live_fit
    fut = []
    for h in range(1, 6):
        fa_h = _vt_A_from_fit(fa_fit, h)
        fb_h = _vt_B_from_fit(fb_fit, h)
        if h == 1:
            w, lam = w1, lam1
            eA, eB, eM = eA1, eB1, eM1_v0
        else:
            w, lam = w5, lam5
            eA, eB, eM = eA5, eB5, eM5_v0
        point_h = (w * fa_h + (1 - w) * fb_h) * (1.0 + lam * st_n)
        if use_quantile:
            fut.append({"A": _band(fa_h, eA), "B": _band(fb_h, eB),
                        "M": _band(point_h, eM)})
        else:
            r = math.sqrt(h)
            fut.append({"A": _mae_band(fa_h, eA, r), "B": _mae_band(fb_h, eB, r),
                        "M": _mae_band(point_h, eM, r)})

    def _mae120(errs):
        tail = errs[-120:]
        return sum(abs(e) for e in tail) / len(tail) if tail else 0.0

    return {
        "past": past, "fut": fut,
        "mae": {"A": _mae120(eA1), "B": _mae120(eB1), "M": _mae120(eM1_v0)},
        "history": history,
        "live": {"w1": w1, "w5": w5, "lam1": lam1, "lam5": lam5},
    }


def _vt_window_stats(history, n_origins):
    """Mixed-forecast backtest stats over the last n_origins history
    records: 1-day/5-day MAPE (%), coverage (%), direction (%)."""
    recs = history[-n_origins:] if n_origins else []
    s1 = {"n": 0, "mape": 0.0, "cov": 0, "dir": 0}
    s5 = {"n": 0, "mape": 0.0, "cov": 0, "dir": 0}
    for r in recs:
        s1["n"] += 1
        s1["mape"] += abs(r["point1"] - r["actual"]) / r["actual"]
        if r["lo1"] <= r["actual"] <= r["hi1"]:
            s1["cov"] += 1
        if (r["point1"] - r["prev"] > 0) == (r["actual"] - r["prev"] > 0):
            s1["dir"] += 1
        if r["actual5"] is not None:
            s5["n"] += 1
            s5["mape"] += abs(r["point5"] - r["actual5"]) / r["actual5"]
            if r["lo5"] <= r["actual5"] <= r["hi5"]:
                s5["cov"] += 1
            if (r["point5"] - r["prev"] > 0) == (r["actual5"] - r["prev"] > 0):
                s5["dir"] += 1
    return {
        "n1": s1["n"], "mape1": 100 * s1["mape"] / s1["n"] if s1["n"] else 0.0,
        "cov1": 100 * s1["cov"] / s1["n"] if s1["n"] else 0.0,
        "dir1": 100 * s1["dir"] / s1["n"] if s1["n"] else 0.0,
        "n5": s5["n"], "mape5": 100 * s5["mape"] / s5["n"] if s5["n"] else 0.0,
        "cov5": 100 * s5["cov"] / s5["n"] if s5["n"] else 0.0,
        "dir5": 100 * s5["dir"] / s5["n"] if s5["n"] else 0.0,
    }


def _vt_next_trading_days(last_d, n=5):
    """Next n A-share trading days after last_d (weekday + CN_HOLIDAYS;
    unknown years degrade to weekday-only)."""
    out, d = [], last_d
    while len(out) < n:
        d = d + timedelta(days=1)
        if _is_cn_trading_day(d):
            out.append(d)
    return out


def _market_cn_load_series():
    """(dates, values) of total-market turnover in 亿元 from the DB table;
    seeds from the bundled Baostock series (2024-10-08 to 2026-12-01) when
    the table is empty. Sync: call via to_thread."""
    with db() as conn:
        rows = conn.execute(
            "SELECT date, amount_yi FROM market_cn_turnover ORDER BY date").fetchall()
        if not rows:
            try:
                seed = json.loads(_MARKET_CN_SEED.read_text())
            except Exception:
                seed = []
            if seed:
                conn.executemany(
                    "INSERT OR IGNORE INTO market_cn_turnover(date, amount_yi) VALUES(?,?)",
                    [(r["date"], float(r["amount_yi"])) for r in seed])
                rows = conn.execute(
                    "SELECT date, amount_yi FROM market_cn_turnover ORDER BY date").fetchall()
    return [r[0] for r in rows], [float(r[1]) for r in rows]


_EM_KLINE_HOSTS = ("push2his.eastmoney.com", "push2.eastmoney.com")


async def _fetch_em_index_amount(secid: str, beg: str, end: str) -> dict:
    """{date: amount_yi} for one index secid from the Eastmoney kline API
    (klt=101, fqt=1, fields f51 date / f57 amount in yuan). Tries push2his
    then push2, each with one retry on transient failure (timeout / 5xx /
    empty payload), 8s per attempt so a dead host fails fast; {} only
    when both hosts fail. A non-empty answer from the first host wins, so
    a slow host never blocks the other."""
    for host in _EM_KLINE_HOSTS:
        if _upstream_manager.is_silenced_url(f"https://{host}/"):
            continue  # push2 系静默中：量潮走 Baostock/新浪兜底
        for attempt in range(2):
            try:
                resp = await upstream_get(
                    f"https://{host}/api/qt/stock/kline/get"
                    f"?secid={secid}&klt=101&fqt=1&beg={beg}&end={end}"
                    "&fields1=f1,f2,f3,f4,f5&fields2=f51,f57",
                    referer=TRENDS_REF, timeout=8)
                data = resp.json().get("data") or {}
                out = {}
                for kl in data.get("klines") or []:
                    parts = kl.split(",")
                    if len(parts) < 2:
                        continue
                    amt = _fnum(parts[1])
                    if amt is not None and amt > 0:
                        out[parts[0]] = amt / 1e8
                if out:
                    return out
            except Exception:
                pass
            if attempt == 0:
                await asyncio.sleep(_UPSTREAM_RETRY_BACKOFF)
    return {}


_BAOSTOCK_LOCK = threading.Lock()  # Baostock is not thread-safe


def _baostock_amount_sync(code: str, beg: str, end: str) -> dict:
    """{date: amount_yi} for one index from Baostock (sync; call via
    to_thread so it never blocks the event loop). code is 'sh.000001' /
    'sz.399106'; beg/end are YYYYMMDD. Baostock amount is in yuan.
    {} on any failure, including a missing baostock install — the import
    is lazy on purpose so a failed pip install can never brick the app.
    Baostock shares one socket across calls: concurrent login/query from
    two threads corrupts it (bad file descriptor / empty results, and in
    the worst case a thread stuck in recv that blocks interpreter exit),
    so the whole login -> query -> logout sequence runs under one lock."""
    try:
        import baostock as bs
    except Exception:
        return {}
    try:
        with _BAOSTOCK_LOCK:
            lg = bs.login()
            if lg.error_code != "0":
                return {}
            try:
                rs = bs.query_history_k_data_plus(
                    code, "date,amount",
                    start_date=f"{beg[:4]}-{beg[4:6]}-{beg[6:]}",
                    end_date=f"{end[:4]}-{end[4:6]}-{end[6:]}",
                    frequency="d", adjustflag="3")
                if rs.error_code != "0":
                    return {}
                out = {}
                for rec in rs.get_data().to_dict("records"):
                    amt = _fnum(rec.get("amount"))
                    d = rec.get("date")
                    if amt is not None and amt > 0 and d:
                        out[str(d)] = amt / 1e8
                return out
            finally:
                try:
                    bs.logout()
                except Exception:
                    pass
    except Exception:
        return {}


async def _fetch_baostock_amount(code: str, beg: str, end: str) -> dict:
    """Async wrapper for the sync Baostock query, bounded at 60s: a hung
    query must not stall the background refresh loop (the thread keeps
    running detached, the waiter moves on)."""
    ticket = None
    try:
        ticket = await _upstream_manager.acquire("baostock", max_wait=5)
        out = await asyncio.wait_for(
            asyncio.to_thread(_baostock_amount_sync, code, beg, end),
            timeout=60)
        _upstream_manager.record(
            "baostock", bool(out),
            None if out else "empty result", ticket)
        return out
    except Exception as e:
        if ticket is not None:
            _upstream_manager.record(
                "baostock", False, f"{type(e).__name__}: {e}", ticket)
        return {}
    finally:
        _upstream_manager.release(ticket)


async def _fetch_sina_today_amount() -> dict:
    """{EM secid: amount_yi} for today from Sina realtime quotes
    (hq.sinajs.cn, same Referer as the quote path). Sina index amount is
    in 万元. Only today's date, only legs with amount > 0, {} on any
    failure. A same-day supplement only — never used for backfill."""
    try:
        resp = await upstream_get(
            "https://hq.sinajs.cn/list=s_sh000001,s_sz399106",
            referer="https://finance.sina.com.cn/", timeout=8)
        text = resp.content.decode("gbk", errors="replace")
    except Exception:
        return {}
    out = {}
    for m in re.finditer(
            r'var hq_str_(s_sh000001|s_sz399106)="([^"]*)";', text):
        fields = m.group(2).split(",")
        # index layout: name, current, change, change%, volume, amount(万元)
        if len(fields) < 6:
            continue
        amt = _fnum(fields[5])
        if amt is not None and amt > 0:
            out["1.000001" if m.group(1) == "s_sh000001"
                else "0.399106"] = amt / 1e4
    return out


async def _market_cn_refresh_series(dates, values):
    """Best-effort daily append: fetch SH+SZ index amounts from Eastmoney
    and upsert. Any failure keeps the stored series (the page serves it
    with a stale marker).

    Fallbacks, per leg, only for trading days Eastmoney missed: Baostock
    backfills history, Sina realtime fills today — but only after the
    15:00 close, so a partial intraday amount can never be stored as the
    day's value. The fetch window always starts at the last stored day,
    so a partial today appended by an earlier refresh is re-fetched and
    replaced by the final close value. Eastmoney stays first; Baostock /
    Sina never overwrite a date Eastmoney already gave us."""
    if not dates:
        return dates, values
    last = datetime.strptime(dates[-1], "%Y-%m-%d").date()
    today = datetime.now(CN_TZ).date()
    if last > today:
        return dates, values
    beg = last.strftime("%Y%m%d")
    end = today.strftime("%Y%m%d")
    sh, sz = await asyncio.gather(
        _fetch_em_index_amount("1.000001", beg, end),
        _fetch_em_index_amount("0.399106", beg, end))
    want = []
    d = last
    while d <= today:
        if _is_cn_trading_day(d):
            want.append(d.isoformat())
        d += timedelta(days=1)
    legs = (("1.000001", "sh.000001", sh), ("0.399106", "sz.399106", sz))
    jobs = {}
    for secid, code, got in legs:
        if any(d not in got for d in want):
            jobs[secid] = _fetch_baostock_amount(code, beg, end)
    if jobs:
        for secid, res in zip(jobs, await asyncio.gather(*jobs.values())):
            got = sh if secid == "1.000001" else sz
            for d, v in res.items():
                if d not in got:
                    got[d] = v
    today_iso = today.isoformat()
    if (today_iso in want and (today_iso not in sh or today_iso not in sz)
            and datetime.now(CN_TZ).hour >= 15):
        sina = await _fetch_sina_today_amount()
        if today_iso not in sh and "1.000001" in sina:
            sh[today_iso] = sina["1.000001"]
        if today_iso not in sz and "0.399106" in sina:
            sz[today_iso] = sina["0.399106"]
    new_dates = sorted(set(sh) & set(sz))
    if not new_dates:
        return dates, values
    rows = [(d, round(sh[d] + sz[d], 1)) for d in new_dates]

    def _upsert():
        with db() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO market_cn_turnover(date, amount_yi) VALUES(?,?)",
                rows)

    await asyncio.to_thread(_upsert)
    merged = dict(zip(dates, values))
    merged.update(dict(rows))
    items = sorted(merged.items())
    return [d for d, _ in items], [v for _, v in items]


def _market_cn_compute(dates, values) -> dict:
    """VolumeTide payload from the full series. Pure function (no I/O):
    one rolling pass gives the past-30d bands (the chart shows the last
    10), the future 5d, and the 120-day backtest row; the future uses the
    trailing 120d fit."""
    n = len(values)
    if n < _MARKET_CN_MIN_ROWS:
        raise ValueError("turnover series too short")
    y = values
    roll = _vt_roll(dates, y)
    bands = {}
    past = roll["past"][-_MARKET_CN_SHOW_PAST:]
    for k in ("A", "B", "M"):
        bands[k] = {
            "lo": [round(p[k][0]) for p in past] + [round(f[k][0]) for f in roll["fut"]],
            "mid": [round(p[k][1]) for p in past] + [round(f[k][1]) for f in roll["fut"]],
            "hi": [round(p[k][2]) for p in past] + [round(f[k][2]) for f in roll["fut"]],
        }
    coverage = {"A": 0, "B": 0, "M": 0}
    for i, p in enumerate(roll["past"]):
        actual = y[n - 30 + i]
        for k in ("A", "B", "M"):
            if p[k][0] <= actual <= p[k][2]:
                coverage[k] += 1
    ma20 = _vt_ma20(y)[-_MARKET_CN_SHOW_PAST:]
    mids5 = [round(f["M"][1]) for f in roll["fut"]]
    m5 = sum(mids5) / len(mids5)
    last = y[-1]
    last_md = dates[-1][5:]
    if m5 < last * 0.95:
        concl = {"key": "down",
                 "text": f"缩量回落：未来 5 日混合中枢约 {m5 / 10000:.2f} 万亿，低于 {last_md} 的 {last / 10000:.2f} 万亿"}
    elif m5 > last * 1.05:
        concl = {"key": "up",
                 "text": f"量能放大：未来 5 日混合中枢约 {m5 / 10000:.2f} 万亿，高于 {last_md} 的 {last / 10000:.2f} 万亿"}
    else:
        concl = {"key": "flat",
                 "text": f"量能持平：未来 5 日混合中枢约 {m5 / 10000:.2f} 万亿，与 {last_md} 的 {last / 10000:.2f} 万亿接近"}
    st120 = _vt_window_stats(roll["history"], 119)
    fut_dates = _vt_next_trading_days(
        datetime.strptime(dates[-1], "%Y-%m-%d").date(), 5)
    return {
        "as_of": dates[-1],
        "latest": round(last, 1), "prev": round(y[-2], 1),
        "change_pct": round((last - y[-2]) / y[-2] * 100, 2) if y[-2] else None,
        "ma20_last": round(ma20[-1], 1),
        "dates": dates[-_MARKET_CN_SHOW_PAST:],
        "actual": [round(v, 1) for v in y[-_MARKET_CN_SHOW_PAST:]],
        "ma20": [round(v, 1) for v in ma20],
        "future_dates": [d.strftime("%Y-%m-%d") for d in fut_dates],
        "bands": bands,
        "mae": {k: round(v, 1) for k, v in roll["mae"].items()},
        "conclusion": concl,
        "coverage30": coverage,
        "backtest": {"mixed_next_day": round(st120["cov1"], 1),
                     "mixed_5d": round(st120["cov5"], 1),
                     "window": f"120 天回测（截至 {dates[-1]}）"},
        "source": "上证+深证成交额（Baostock 种子数据，东财日更）",
    }


def _cn_expected_asof(now: Optional[datetime] = None) -> str:
    """Latest trading day whose turnover should exist by `now` (ISO date):
    today once the 15:00 close has passed, else the previous trading day."""
    now = now or datetime.now(CN_TZ)
    d = now.date()
    if now.hour < 15:
        d -= timedelta(days=1)
    while not _is_cn_trading_day(d):
        d -= timedelta(days=1)
    return d.isoformat()


def _market_cn_is_stale(as_of: str) -> bool:
    """True when the series ends before the last trading day whose data
    should exist — the page then shows （数据可能过期）. A refresh that
    fails quietly must not look fresh."""
    return (as_of or "") < _cn_expected_asof()


def _market_cn_verify(payload):
    """Verify table for /api/market/cn: persist first-issued mixed
    forecasts and judge the past 10 trading days against them. Sync:
    call via to_thread. First issue wins (INSERT OR IGNORE); a past
    date with no record predates this feature and shows -- until the
    table fills up over ~2 weeks. Hit/miss is always judged against
    the forecast as issued, never a recomputed band. Rows are newest
    first (the 5 future days on top, then the past 10); the chart itself
    stays chronological."""
    fut_dates = payload["future_dates"]
    n_past = len(payload["dates"])
    fut_lo = payload["bands"]["M"]["lo"][n_past:]
    fut_hi = payload["bands"]["M"]["hi"][n_past:]
    issued_on = datetime.now(CN_TZ).date().isoformat()
    actual_by_date = dict(zip(payload["dates"], payload["actual"]))
    with db() as conn:
        conn.executemany(
            "INSERT OR IGNORE INTO market_cn_forecasts(date, lo, hi, issued_on)"
            " VALUES(?,?,?,?)",
            [(d, float(lo), float(hi), issued_on)
             for d, lo, hi in zip(fut_dates, fut_lo, fut_hi)])
        rows = conn.execute(
            "SELECT date, lo, hi FROM market_cn_forecasts").fetchall()
    fc = {r["date"]: (float(r["lo"]), float(r["hi"])) for r in rows}
    out_rows = []
    hits = verified = 0
    for d in list(payload["dates"]) + list(fut_dates):
        lo_hi = fc.get(d)
        actual = actual_by_date.get(d)
        if lo_hi is None or actual is None:
            verdict = None
        else:
            lo, hi = lo_hi
            verified += 1
            if lo <= actual <= hi:
                verdict = "命中"
                hits += 1
            elif actual < lo:
                verdict = f"偏低 {round((lo - actual) / lo * 100, 1)}%"
            else:
                verdict = f"偏高 {round((actual - hi) / hi * 100, 1)}%"
        out_rows.append({
            "date": d,
            "lo": round(lo_hi[0], 1) if lo_hi else None,
            "hi": round(lo_hi[1], 1) if lo_hi else None,
            "actual": round(actual, 1) if actual is not None else None,
            "verdict": verdict,
        })
    return {"rows": list(reversed(out_rows)), "hits": hits,
            "verified": verified}


_MARKET_CN_REFRESH_RETRY_SECS = 900  # 15 min between post-close attempts
_MARKET_CN_REFRESH_TASK = None  # running background refresh task, if any


async def _market_cn_recompute() -> tuple:
    """(payload, stale) from the stored series: load from the DB, compute,
    verify, cache. No live upstream fetch — the page answers from the DB
    in milliseconds (compute is ~0.03s); the daily append runs in the
    background and refreshes this cache when it lands."""
    dates, values = await asyncio.to_thread(_market_cn_load_series)
    payload = _market_cn_compute(dates, values)
    payload["verify"] = await asyncio.to_thread(_market_cn_verify, payload)
    _MARKET_CN_CACHE["payload"] = payload
    _MARKET_CN_CACHE["fetched_at"] = time.time()
    return payload, _market_cn_is_stale(payload["as_of"])


async def _market_cn_refresh_once() -> bool:
    """One background append attempt. Returns True when the stored series
    already reaches the last expected trading day; False when it is still
    behind (hosts down / a leg incomplete). When the series advances — or
    today's value changes (a partial intraday row replaced by the final
    close value) — the cached payload is recomputed so the next page open
    shows the new data."""
    dates, values = await asyncio.to_thread(_market_cn_load_series)
    before = (dates[-1], values[-1]) if dates else ("", None)
    dates, values = await _market_cn_refresh_series(dates, values)
    if not dates:
        return False
    if (dates[-1], values[-1]) != before:
        await _market_cn_recompute()
    return dates[-1] >= _cn_expected_asof()


async def _market_cn_refresh_bg():
    """One background attempt triggered by a stale page open. Never raises;
    a failed attempt leaves the stored series (and its stale mark) for the
    next trigger."""
    global _MARKET_CN_REFRESH_TASK
    try:
        await _market_cn_refresh_once()
    except Exception as e:
        log_error("market_cn", f"background refresh failed: {e!r}")
    finally:
        _MARKET_CN_REFRESH_TASK = None


def _market_cn_trigger_refresh():
    """Start one background refresh when none is running. Called from the
    request path after a stale recompute; the page itself never waits on
    it."""
    global _MARKET_CN_REFRESH_TASK
    t = _MARKET_CN_REFRESH_TASK
    if t is not None and not t.done():
        return
    _MARKET_CN_REFRESH_TASK = asyncio.create_task(_market_cn_refresh_bg())


async def _market_cn_refresh_loop():
    """Daily post-close refresh: first attempt at 15:30 (or shortly after
    startup when already past 15:30); on failure retry every 15 minutes
    until the series reaches the last expected trading day, then wait for
    the next day 15:30. Never raises; cancelled on shutdown."""
    await asyncio.sleep(15)
    while True:
        now = datetime.now(CN_TZ)
        target = now.replace(hour=15, minute=30, second=0, microsecond=0)
        if now < target:
            await asyncio.sleep(max(1.0, (target - now).total_seconds()))
        while True:
            ok = False
            try:
                ok = await _market_cn_refresh_once()
            except Exception as e:
                log_error("market_cn", f"post-close refresh failed: {e!r}")
            if ok:
                break
            log_error("market_cn",
                      "post-close refresh: series still behind expected asof")
            _wstat("market_cn_refresh", last_run=time.time(),
                   last_result="upstream down, retrying")
            await asyncio.sleep(_MARKET_CN_REFRESH_RETRY_SECS)
        _wstat("market_cn_refresh", last_run=time.time(),
               last_result="series current")
        now = datetime.now(CN_TZ)
        nxt = (now + timedelta(days=1)).replace(
            hour=15, minute=30, second=0, microsecond=0)
        _wstat("market_cn_refresh", next_run=nxt.timestamp())
        await asyncio.sleep(max(1.0, (nxt - now).total_seconds()))


async def _market_cn_payload() -> tuple:
    """(payload, stale) for /api/market/cn. Global cache, 1h TTL. The
    request path never touches upstream: it answers from the stored
    series (compute is ~0.03s) and triggers one background refresh when
    the series is behind, so a dead Eastmoney never slows the page.
    503 only when nothing was ever computed."""
    now = time.time()
    hit = _MARKET_CN_CACHE
    if hit["payload"] is not None and now - hit["fetched_at"] < _MARKET_CN_TTL:
        return hit["payload"], _market_cn_is_stale(hit["payload"]["as_of"])
    try:
        payload, stale = await _market_cn_recompute()
    except Exception:
        if hit["payload"] is not None:
            return hit["payload"], True
        raise HTTPException(503, "A股量潮数据暂不可用，请稍后重试")
    if stale:
        _market_cn_trigger_refresh()
    return payload, stale


async def _fetch_tencent_daily_closes(secid: str, days: int = 240) -> dict:
    """{date: close} from Tencent ifzq fqkline for A-share (1./0.) and
    HK (116.) secids; {} otherwise/on failure. Eastmoney push2his is
    unreachable from sj2, and ETF/fund holdings (ETF联接 ~94% in one
    ETF, FOF sub-holdings) are never in stock_daily_cache, so without
    this their beta replay got no daily changes at all (55 funds stuck
    n=0 on 2026-12-17). Bare ifzq host, same as trends."""
    prefix, _, code = secid.partition(".")
    sym = {"1": f"sh{code}", "0": f"sz{code}", "116": f"hk{code}"}.get(prefix)
    if not sym or not code.isdigit():
        return {}
    try:
        resp = await upstream_get(
            "https://ifzq.gtimg.cn/appstock/app/fqkline/get"
            f"?param={sym},day,,,{days + 60},qfq", timeout=15)
        node = ((resp.json().get("data") or {}).get(sym)) or {}
        rows = node.get("qfqday") or node.get("day") or []
        out = {}
        for row in rows:
            if len(row) >= 3:
                try:
                    out[row[0]] = float(row[2])
                except (TypeError, ValueError):
                    continue
        return out
    except Exception:
        return {}


_daily_fail_until: dict = {}   # secid -> ts; no daily closes anywhere
DAILY_NO_DATA_BACKOFF = 24 * 3600


async def fetch_daily_closes(secid: str, days: int = 240) -> dict:
    """{date: close} daily closes for one secid from the Eastmoney kline
    API (klt=101, fqt=1), DB-cached in stock_daily_cache. A cache younger
    than a day is served as-is when it already reaches back `days` (plus
    buffer). When Eastmoney fails or returns nothing, A-share secids fall
    back to fuyao daily closes (v1.4.8, written to the same cache); other
    markets fall back to Yahoo daily closes, and anything still empty
    returns whatever is cached."""
    with db() as conn:
        rows = conn.execute(
            "SELECT date, close, fetched_at FROM stock_daily_cache WHERE secid=?",
            (secid,)).fetchall()
    cached = {r["date"]: r["close"] for r in rows}
    beg = (datetime.now(CN_TZ) - timedelta(days=days + 30)).strftime("%Y%m%d")
    if rows and time.time() - max(r["fetched_at"] for r in rows) < BETA_TTL \
            and min(cached) <= beg:
        return cached
    if time.time() < _daily_fail_until.get(secid, 0):
        # Every source (Eastmoney/Tencent/fuyao/Yahoo) already came
        # back empty for this secid and nothing is cached: bond and
        # other no-kline holdings must not re-run the 4-source
        # fallback chain on every beta/prewarm pass. Retry tomorrow.
        return cached
    fresh = {}
    try:
        resp = await upstream_get(
            "https://push2his.eastmoney.com/api/qt/stock/kline/get"
            f"?secid={secid}&fields1=f1,f2,f3&fields2=f51,f52,f53"
            f"&klt=101&fqt=1&beg={beg}&end=20500101",
            referer=TRENDS_REF, timeout=15)
        klines = ((resp.json().get("data") or {}).get("klines")) or []
        for row in klines:
            f = row.split(",")
            if len(f) >= 3:
                try:
                    fresh[f[0]] = float(f[2])
                except ValueError:
                    continue
    except Exception:
        fresh = {}
    if not fresh:
        # Eastmoney kline failed/empty (push2his unreachable from sj2)
        # -> Tencent ifzq daily closes (A/HK incl. ETFs).
        fresh = await _fetch_tencent_daily_closes(secid, days)
    if not fresh and FUYAO_ENABLED:
        # Still empty -> fuyao fallback (v1.4.8, A-share only; other
        # markets keep whatever is cached).
        fresh = await fetch_daily_closes_fuyao(secid)
    if not fresh:
        # Kline + fuyao both empty (HK/US have no fuyao coverage) ->
        # Yahoo daily closes; still {} when Yahoo fails, and the stale
        # cache below is what the caller gets.
        try:
            fresh = await _fetch_yahoo_daily_closes(secid, days)
        except Exception:
            fresh = {}
    if fresh:
        _daily_fail_until.pop(secid, None)
        now = time.time()
        with db() as conn:
            conn.executemany(
                "INSERT INTO stock_daily_cache(secid, date, close, fetched_at) "
                "VALUES(?,?,?,?) ON CONFLICT(secid, date) DO UPDATE SET "
                "close=excluded.close, fetched_at=excluded.fetched_at",
                [(secid, d, c, now) for d, c in fresh.items()])
        cached.update(fresh)
    elif not cached:
        _daily_fail_until[secid] = time.time() + DAILY_NO_DATA_BACKOFF
    return cached


def _daily_changes(closes: dict) -> dict:
    """{date: change%} vs the stock's own previous trading day."""
    dates = sorted(closes)
    out = {}
    for prev, cur in zip(dates, dates[1:]):
        if closes[prev]:
            out[cur] = (closes[cur] - closes[prev]) / closes[prev] * 100
    return out


async def _holding_daily_changes(h: dict, mmap) -> dict:
    """Daily change% map for one holding via Eastmoney kline; {} when no
    secid yields enough closes. JP/KR/TW resolve by name like trends;
    holdings with a known market (overseas archive) use the exact
    code + market secid only."""
    c = (h["code"] or "").strip().upper()
    direct = _direct_em_secid(c, h.get("market"))
    if direct:
        closes = await fetch_daily_closes(direct)
        if len(closes) >= 30:
            _us_prefix_cache[c] = direct.split(".", 1)[0]
            return _daily_changes(closes)
        return {}
    if _em_want_types(c, mmap):
        secid = await resolve_em_secid(c, h.get("name"), mmap)
        secids = [secid] if secid else []
    else:
        secids = _secid_candidates(c, mmap)
    for secid in secids:
        closes = await fetch_daily_closes(secid)
        if len(closes) >= 30:
            _us_prefix_cache[c] = secid.split(".", 1)[0]
            return _daily_changes(closes)
    # FOF sub-fund holding (not exchange-traded, no kline): its daily
    # NAV change% is the holding's daily change. Name-gated so a stock
    # code that collides with a fund code never takes this path.
    if re.fullmatch(r"\d{6}", c) and re.search(
            r"基金|债券|混合|货币|QDII|FOF|联接|指数型|股票型",
            h.get("name") or ""):
        try:
            rows = await fetch_nav_history(c, BETA_WINDOW + 10)
        except Exception:
            rows = []
        if len(rows) >= 30:
            return {d: chg for d, chg in rows}
    return {}


def _ols_beta(pairs: list):
    """OLS actual = α + β·est over [(est, actual)] pairs, β clamped to
    [0.5, 1.5] and α (recomputed with the clamped β) to [-0.5, 0.5]."""
    n = len(pairs)
    mx = sum(p[0] for p in pairs) / n
    my = sum(p[1] for p in pairs) / n
    sxx = sum((p[0] - mx) ** 2 for p in pairs)
    sxy = sum((p[0] - mx) * (p[1] - my) for p in pairs)
    beta = sxy / sxx if sxx > 0 else 1.0
    beta = min(1.5, max(0.5, beta))
    alpha = min(0.5, max(-0.5, my - beta * mx))
    return alpha, beta


def _beta_row(code: str) -> Optional[dict]:
    # Not memoized: backfill compares old/new rows around a recompute.
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM fund_beta WHERE fund_code=?", (code,)).fetchone()
    return dict(row) if row else None


def _credibility(row: Optional[dict]) -> Optional[str]:
    """P4 tier from stored MAE (calibrated preferred): ≤0.3 高, ≤0.6 中,
    else 低. None when no backtest data exists for the fund."""
    if not row:
        return None
    mae = row.get("mae_cal")
    if mae is None:
        mae = row.get("mae_raw")
    if mae is None:
        return None
    return "高" if mae <= 0.3 else ("中" if mae <= 0.6 else "低")


# Drift monitor v1 (2026-12-03, minimal): reuse the stored fund_beta
# backtest MAE — no new table, no scheduled job, no live calls.
# compute_fund_beta replays the CURRENT disclosed holdings over the past
# BETA_WINDOW NAV days against official JZZZL, so mae is the mean
# |TrueNAV daily change − official daily change| in percentage points.
# v1 reports mae_cal when present, else mae_raw; a fund is flagged when
# mae > DRIFT_THRESHOLD_PCT. Window is 60 days (the beta window), not
# 30: a 30-day window would need a second backtest pass for no gain.
# (Threshold/window constants live with BETA_WINDOW; the endpoint below
# uses the threshold as its default, so they must be defined before it.)
def drift_rows(beta_by_code, fund_names, threshold=DRIFT_THRESHOLD_PCT):
    """Per-fund drift rows from stored fund_beta rows (pure, testable).

    beta_by_code: {fund_code: fund_beta row dict or None};
    fund_names: {fund_code: display name}. Each row: fund_code,
    fund_name, mae (calibrated preferred), mae_raw, mae_cal, n (paired
    days), window_days, over_threshold, status ok/over/unknown.
    Sorted over-threshold first, then MAE desc; unknown (no backtest)
    last.
    """
    rows = []
    for code, name in fund_names.items():
        beta = beta_by_code.get(code) or {}
        mae_cal = beta.get("mae_cal")
        mae_raw = beta.get("mae_raw")
        mae = mae_cal if mae_cal is not None else mae_raw
        n = beta.get("n") or 0
        if mae is None or n <= 0:
            rows.append({"fund_code": code, "fund_name": name, "mae": None,
                         "mae_raw": mae_raw, "mae_cal": mae_cal, "n": n,
                         "window_days": DRIFT_WINDOW_DAYS,
                         "over_threshold": False, "status": "unknown"})
        else:
            rows.append({"fund_code": code, "fund_name": name,
                         "mae": round(float(mae), 2),
                         "mae_raw": round(float(mae_raw), 2) if mae_raw is not None else None,
                         "mae_cal": round(float(mae_cal), 2) if mae_cal is not None else None,
                         "n": n, "window_days": DRIFT_WINDOW_DAYS,
                         "over_threshold": float(mae) > threshold,
                         "status": "over" if float(mae) > threshold else "ok"})
    rows.sort(key=lambda r: (r["status"] != "over",
                             r["mae"] is None,
                             -(r["mae"] or 0)))
    return rows


def _calibrate_curve(pts: list, row: Optional[dict]) -> list:
    """Apply the card's beta calibration to every curve bucket except
    the last: the last point is the live estimate, already calibrated by
    the caller. No usable beta row (or fewer than 2 points) -> the
    series is returned unchanged."""
    if not pts or len(pts) < 2 or not row:
        return pts
    if row.get("beta") is None or row.get("alpha") is None:
        return pts
    return [[ts, round(_apply_beta(v, row), 2)] for ts, v in pts[:-1]] + [pts[-1]]


def _apply_beta(est_pct: float, row: Optional[dict]) -> float:
    if row and row.get("beta") is not None and row.get("alpha") is not None:
        return row["alpha"] + row["beta"] * est_pct
    return est_pct


async def _compute_bond_beta(code: str, ftype: str, store_stock) -> dict:
    """Fit + store the bond alpha/beta for one bond / 指数型-固收 fund.

    Replay: selected proxy ETF daily change (qfq closes via
    fetch_daily_closes, 511200 dates before its listing filled from
    511030) vs official NAV daily change, last 60 NAV days, min 40
    pairs; OLS beta clamped [0, 3], alpha +/-0.05pp. Below 40 pairs
    (new fund) alpha/beta stay NULL and the live estimate uses the
    unscaled (clamped) proxy. Also writes the fund_beta n=0 negative
    cache via store_stock so the stock path never refits this fund.
    Background-only: may wait on the F10 benchmark refresh so the
    selection (and therefore the fitted proxy) is the live one."""
    store_stock(None, None, 0, None, None)

    def _store(alpha, beta, n, mae_raw, mae_cal, proxy_code):
        row = {"fund_code": code, "alpha": alpha, "beta": beta, "n": n,
               "mae_raw": mae_raw, "mae_cal": mae_cal,
               "proxy_code": proxy_code, "updated_at": time.time()}
        with db() as conn:
            conn.execute(
                "INSERT INTO fund_bond_beta(fund_code, alpha, beta, n, "
                "mae_raw, mae_cal, proxy_code, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(fund_code) DO UPDATE "
                "SET alpha=excluded.alpha, beta=excluded.beta, "
                "n=excluded.n, mae_raw=excluded.mae_raw, "
                "mae_cal=excluded.mae_cal, "
                "proxy_code=excluded.proxy_code, "
                "updated_at=excluded.updated_at",
                (code, alpha, beta, n, mae_raw, mae_cal, proxy_code,
                 row["updated_at"]))
        _memo_invalidate("bond_beta", code)
        return row

    cached = _fund_benchmark_cached(code)
    fetched = cached.get("fetched_at") if cached else None
    if not (isinstance(fetched, (int, float))
            and time.time() - fetched < FUND_BENCHMARK_TTL):
        t = _benchmark_tasks.get(code)
        try:
            if t is not None and not t.done():
                await t
            else:
                await _refresh_fund_benchmark(code)
        except Exception:
            pass    # stale/empty benchmark -> name/FTYPE selection
        cached = _fund_benchmark_cached(code)
    name = _fund_name_cached(code) or (cached or {}).get("fund_name") or ""
    holdings = _holdings_cached(code)
    if not holdings:
        try:
            holdings = (await fetch_holdings(code))["holdings"]
        except Exception:
            holdings = []
    proxy_code = _bond_proxy_code_for(
        name, (cached or {}).get("benchmark"), ftype, holdings)
    secid = BOND_PROXY_CATALOG[proxy_code][0]
    changes = _daily_changes(await fetch_daily_closes(secid))
    fallback = _BOND_PROXY_FALLBACK.get(proxy_code)
    if fallback:
        merged = _daily_changes(await fetch_daily_closes(
            BOND_PROXY_CATALOG[fallback][0]))
        merged.update(changes)    # selected proxy wins where it exists
        changes = merged
    nav_rows = await fetch_nav_history(code, BETA_WINDOW)
    pairs = [(changes[d], official) for d, official in nav_rows
             if d in changes]
    n = len(pairs)
    if n == 0:
        return _store(None, None, 0, None, None, proxy_code)
    mae_raw = sum(abs(x - y) for x, y in pairs) / n
    if n < _BOND_BETA_MIN_N:
        return _store(None, None, n, mae_raw, None, proxy_code)
    alpha, beta = _ols_bond_beta(pairs)
    mae_cal = sum(abs(alpha + beta * x - y) for x, y in pairs) / n
    return _store(alpha, beta, n, mae_raw, mae_cal, proxy_code)


async def compute_fund_beta(code: str) -> Optional[dict]:
    """Fit and store α/β for one fund. Ineligible funds (MRF, money
    type, no stock holdings) store an n=0 row as a daily negative
    cache; bond / 指数型-固收 funds fit fund_bond_beta instead.
    Returns the stored row dict, or None for ineligible funds."""
    def _store(alpha, beta, n, mae_raw, mae_cal):
        row = {"fund_code": code, "alpha": alpha, "beta": beta, "n": n,
               "mae_raw": mae_raw, "mae_cal": mae_cal, "updated_at": time.time()}
        with db() as conn:
            conn.execute(
                "INSERT INTO fund_beta(fund_code, alpha, beta, n, mae_raw, mae_cal, updated_at) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(fund_code) DO UPDATE SET "
                "alpha=excluded.alpha, beta=excluded.beta, n=excluded.n, "
                "mae_raw=excluded.mae_raw, mae_cal=excluded.mae_cal, "
                "updated_at=excluded.updated_at",
                (code, alpha, beta, n, mae_raw, mae_cal, row["updated_at"]))
        _memo_invalidate("beta", code)
        return row

    if _is_mrf_code(code):
        _store(None, None, 0, None, None)
        return None
    ftype = await fetch_fund_type(code) or ""
    if "货币" in ftype:
        _store(None, None, 0, None, None)
        return None
    if _is_bond_proxy_ftype(ftype):
        return await _compute_bond_beta(code, ftype, _store)
    hold = await fetch_holdings(code)
    holdings = hold["holdings"]
    coverage = sum(h["weight"] for h in holdings)
    if coverage <= 0:
        _store(None, None, 0, None, None)
        return None
    mmap = await fetch_stock_market_map(code)
    try:
        stock_position = await fetch_stock_position(code)
    except Exception:
        stock_position = None
    residual = _residual_pct(coverage, stock_position)
    nav_rows = await fetch_nav_history(code, BETA_WINDOW)
    changes = {}
    for h in holdings:
        changes[h["code"]] = await _holding_daily_changes(h, mmap)
    # TrueNAV 1.3: replay the same half-blend as the live estimate, so
    # alpha/beta recalibrate on the new formula (freezing the 1.2 beta
    # would halve the blend gain). Theme weights are the current
    # holdings' top-3 main themes, same basis as _theme_blend_changes;
    # bk daily changes come from last.js (140 bars cover the 60-day
    # window). A theme with no bk change that day (index not yet
    # published, e.g. 被动元件 before 2026-08-03) is dropped and the
    # rest renormalized; no usable theme -> 1.2 disclosed-average fill.
    theme_weights = []
    theme_daily = {}
    if residual > 0:
        with db() as conn:
            main_themes = _stock_main_themes(
                conn, [h["code"] for h in holdings if h["code"]])
        theme_weights = _fund_theme_weights(holdings, main_themes)[:3]
        if sum(w for _, w in theme_weights) >= _THEME_BLEND_MIN_WEIGHT:
            bks = [_SECTOR_THEME_BY_ID[tid][2] for tid, _ in theme_weights
                   if tid in _SECTOR_THEME_BY_ID]
            got = await asyncio.gather(
                *[_fetch_bk_daily_changes(bk) for bk in bks],
                return_exceptions=True)
            daily_by_bk = {bk: (v if isinstance(v, dict) else {})
                           for bk, v in zip(bks, got)}
            theme_daily = {
                tid: daily_by_bk.get(_SECTOR_THEME_BY_ID[tid][2], {})
                for tid, _ in theme_weights if tid in _SECTOR_THEME_BY_ID}
        else:
            theme_weights = []
    pairs = []
    for nav_date, official in nav_rows:
        num, quoted_w = 0.0, 0.0
        for h in holdings:
            chg = changes.get(h["code"], {}).get(nav_date)
            if chg is not None:
                num += h["weight"] * chg
                quoted_w += h["weight"]
        if quoted_w < 0.5 * coverage:
            continue
        disclosed_avg = num / quoted_w if quoted_w else 0.0
        theme_change = _theme_norm_change(
            theme_weights,
            {tid: daily.get(nav_date) for tid, daily in theme_daily.items()})
        if theme_change is not None:
            disclosed_avg = 0.5 * disclosed_avg + 0.5 * theme_change
        est = num / 100 + (residual * disclosed_avg / 100 if quoted_w else 0.0)
        pairs.append((est, official))
    n = len(pairs)
    if n == 0:
        _store(None, None, 0, None, None)
        return None
    mae_raw = sum(abs(e - o) for e, o in pairs) / n
    if n < BETA_MIN_N:
        return _store(None, None, n, mae_raw, None)
    alpha, beta = _ols_beta(pairs)
    mae_cal = sum(abs(alpha + beta * e - o) for e, o in pairs) / n
    return _store(alpha, beta, n, mae_raw, mae_cal)


async def _compute_beta_bg(code: str):
    try:
        await compute_fund_beta(code)
        _beta_fail_at.pop(code, None)
    except Exception as e:
        _beta_fail_at[code] = time.time()
        log_error("beta", f"{code}: {e!r}")
        print(f"[beta] compute failed for {code}: {e!r}", flush=True)
    finally:
        if _beta_tasks.get(code) is asyncio.current_task():
            _beta_tasks.pop(code, None)


def _beta_updated_ts(row) -> Optional[float]:
    """fund_beta.updated_at as epoch float, or None when the stored
    value is not numeric. A text date once wedged recalibration (the
    freshness subtraction crashed / never matched); non-numeric counts
    as expired everywhere."""
    if not row:
        return None
    ts = row.get("updated_at")
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return None
    return float(ts)


def _ensure_beta(code: str):
    """Schedule a background β compute when the stored row is missing or
    older than a day. Never blocks the caller; estimates use the raw
    value until the row lands (next 30s cache refresh picks it up).
    Failures back off 600s so an upstream outage doesn't retry every
    estimates refresh. Bond / 指数型-固收 funds judge freshness on
    fund_bond_beta (their fund_beta row is a permanent n=0 negative
    cache -- judging on it would either refit daily forever or, once
    fresh, never fit the bond beta at all); a fresh bond row fitted
    on a different proxy than today's selection also refits now."""
    if _is_bond_proxy_ftype(_ftype_cached(code)):
        row = _bond_beta_row(code)
        ts = _beta_updated_ts(row)
        if ts is not None and time.time() - ts < BETA_TTL:
            fitted = (row or {}).get("proxy_code")
            sel = _bond_selection_cached(code)
            if not fitted or fitted == sel or \
                    {fitted, sel} == {"511200", "511030"}:
                return
    else:
        ts = _beta_updated_ts(_beta_row(code))
        if ts is not None and time.time() - ts < BETA_TTL:
            return
    if time.time() - _beta_fail_at.get(code, 0) < 600:
        return
    t = _beta_tasks.get(code)
    if t and not t.done():
        return
    _beta_tasks[code] = asyncio.create_task(_compute_beta_bg(code))


async def _beta_loop():
    """Daily β recalibration for all watchlisted funds after the CN
    close (15:35 CST). Lazy _ensure_beta covers funds added intraday."""
    await asyncio.sleep(30 + random.uniform(0, 60))
    last_run = None
    while True:
        try:
            now = datetime.now(CN_TZ)
            today = now.strftime("%Y-%m-%d")
            nxt = now.replace(hour=15, minute=35, second=0, microsecond=0)
            if nxt <= now:
                nxt += timedelta(days=1)
            _wstat("beta", next_run=nxt.timestamp())
            if now.hour * 60 + now.minute >= 15 * 60 + 35 and last_run != today:
                last_run = today
                await asyncio.sleep(random.uniform(0, 300))  # after-close work, no rush
                with db() as conn:
                    codes = [r[0] for r in conn.execute(
                        "SELECT fund_code FROM user_funds "
                        "UNION SELECT fund_code FROM user_holdings"
                        ).fetchall()]
                for code in codes:
                    # Register in _beta_tasks so lazy _ensure_beta and
                    # the backfill loop dedupe against the daily run
                    # (and vice versa: skip funds already computing).
                    t = _beta_tasks.get(code)
                    if t is not None and not t.done():
                        continue
                    t = asyncio.create_task(
                        _jittered(_compute_beta_bg(code)))
                    _beta_tasks[code] = t
                    await t
                _wstat("beta", last_run=time.time(),
                       last_result=f"daily recalibration for {len(codes)} funds")
                if codes:
                    print(f"[beta] daily recalibration for {len(codes)} funds",
                          flush=True)
        except Exception as e:
            log_error("beta-loop", repr(e))
            print(f"[beta] loop failed: {e!r}", flush=True)
        await asyncio.sleep(600)


def _beta_expired_codes(limit: int = _BETA_BACKFILL_BATCH):
    """(runnable expired codes, total expired) for the full β
    recalibration backfill. Expired means deliberately invalidated
    (updated_at<=0, the formula-upgrade marker) or non-numeric — NOT
    merely older than BETA_TTL: daily freshness stays with _beta_loop
    (watchlist) and lazy _ensure_beta, so this never turns into a
    daily full recompute. Watchlisted funds first; codes inside the
    600s failure backoff or with a compute already running are left
    out of the runnable batch but still counted in the total."""
    with db() as conn:
        rows = conn.execute(
            "SELECT b.fund_code FROM fund_beta b "
            "LEFT JOIN (SELECT DISTINCT fund_code FROM user_funds) w "
            "ON w.fund_code = b.fund_code "
            "WHERE typeof(b.updated_at) NOT IN ('integer', 'real') "
            "OR b.updated_at <= 0 "
            "ORDER BY (w.fund_code IS NULL), b.fund_code").fetchall()
    now = time.time()
    runnable = []
    for r in rows:
        code = r[0]
        if now - _beta_fail_at.get(code, 0) < 600:
            continue
        t = _beta_tasks.get(code)
        if t is not None and not t.done():
            continue
        runnable.append(code)
    return runnable[:limit], len(rows)


async def _beta_structurally_unquotable(code: str) -> bool:
    """True when disclosed holdings with any possible daily-change
    source (A/HK/US codes) weigh <50% of coverage, so compute_fund_beta
    can never pair a single day (e.g. bond-heavy 028488, UST QDII
    100050). Deterministic from the holdings list, not from fetch
    success, so a transient outage never falsely converges a fund."""
    try:
        hold = await fetch_holdings(code)
    except Exception:
        return False
    holdings = hold.get("holdings") or []
    coverage = sum(h["weight"] for h in holdings)
    if coverage <= 0:
        return False
    quotable = 0.0
    for h in holdings:
        c = (h.get("code") or "").strip().upper()
        if re.fullmatch(r"\d{5,6}", c) or re.fullmatch(
                r"[A-Z][A-Z0-9.\-]*", c) or (
                _ISIN_RE.match(c) and c[:2] in ("JP", "KR", "TW")):
            quotable += h["weight"]
    return quotable < 0.5 * coverage


async def _beta_backfill_one(code: str, sem: asyncio.Semaphore) -> bool:
    """Recalibrate one expired fund. Never clobbers a good stored β:
    compute_fund_beta stores an n=0 row when upstream data is missing,
    so if that lands over an old n>0 row the old alpha/beta/n/mae are
    restored with updated_at=0 — the fund stays expired and retries
    after the 600s backoff. Ineligible funds (bond/money/MRF, old n=0
    too) keep the fresh n=0 row and converge."""
    try:
        async with sem:
            old = _beta_row(code)
            try:
                await compute_fund_beta(code)
            except Exception as e:
                _beta_fail_at[code] = time.time()
                log_error("beta-backfill", f"{code}: {e!r}")
                print(f"[beta-backfill] {code} failed: {e!r}", flush=True)
                return False
            new = _beta_row(code)
            if (new and not (new.get("n") or 0)
                    and old and (old.get("n") or 0) > 0):
                # Bond / money / MRF funds keep a permanent fund_beta
                # n=0 (bond alpha/beta lives in fund_bond_beta, just
                # refit by the compute above): converge on the fresh
                # n=0 instead of restoring the old row as expired and
                # recomputing this fund in every backfill round.
                _ft = _ftype_cached(code)
                if _is_mrf_code(code) or "货币" in _ft or \
                        _is_bond_proxy_ftype(_ft):
                    _beta_fail_at.pop(code, None)
                    return True
                # Structurally unquotable holdings (bonds/UST etc. with
                # no daily-change source) can never reach the 50%
                # quoted-weight gate, however often we retry: keep the
                # old beta and converge instead of retrying forever.
                structural = await _beta_structurally_unquotable(code)
                with db() as conn:
                    conn.execute(
                        "UPDATE fund_beta SET alpha=?, beta=?, n=?, "
                        "mae_raw=?, mae_cal=?, updated_at=? "
                        "WHERE fund_code=?",
                        (old.get("alpha"), old.get("beta"), old.get("n"),
                         old.get("mae_raw"), old.get("mae_cal"),
                         time.time() if structural else 0, code))
                _memo_invalidate("beta", code)
                if structural:
                    _beta_fail_at.pop(code, None)
                    print(f"[beta-backfill] {code} holdings structurally "
                          f"unquotable, kept old beta (n={old.get('n')}), "
                          f"converged", flush=True)
                    return True
                _beta_fail_at[code] = time.time()
                print(f"[beta-backfill] {code} recompute n=0, kept old "
                      f"beta (n={old.get('n')}), will retry", flush=True)
                return False
            _beta_fail_at.pop(code, None)
            return True
    finally:
        if _beta_tasks.get(code) is asyncio.current_task():
            _beta_tasks.pop(code, None)


async def _beta_backfill_once(limit: int = _BETA_BACKFILL_BATCH) -> dict:
    """One backfill batch (<=limit funds, concurrency 2). Pure
    background: each compute registers in _beta_tasks so lazy
    _ensure_beta dedupes against it; estimate requests never wait."""
    codes, remaining = _beta_expired_codes(limit)
    stats = {"processed": 0, "ok": 0, "failed": 0, "remaining": remaining}
    if codes:
        sem = asyncio.Semaphore(_BETA_BACKFILL_CONC)
        tasks = []
        for code in codes:
            t = asyncio.create_task(_beta_backfill_one(code, sem))
            _beta_tasks[code] = t
            tasks.append(t)
        results = await asyncio.gather(*tasks, return_exceptions=True)
        stats["processed"] = len(codes)
        for code, r in zip(codes, results):
            if r is True:
                stats["ok"] += 1
            elif isinstance(r, Exception):
                # Unexpected (non-compute) failure: still back off so a
                # persistent error can't hot-loop the same batch.
                _beta_fail_at[code] = time.time()
                log_error("beta-backfill", f"{code}: {r!r}")
        stats["failed"] = stats["processed"] - stats["ok"]
        _, stats["remaining"] = _beta_expired_codes(0)
    _wstat("beta_backfill", last_run=time.time(),
           remaining=stats["remaining"],
           last_result=(f"processed={stats['processed']} ok={stats['ok']} "
                        f"failed={stats['failed']} "
                        f"remaining={stats['remaining']}"))
    return stats


async def _beta_backfill_loop():
    """Full β recalibration after a formula upgrade invalidates stored
    rows (updated_at=0): drains every expired fund in rate-limited
    batches (watchlist first), then rechecks hourly, so the next
    upgrade only has to zero updated_at again to auto-converge. Daily
    freshness is NOT this loop's job (see _beta_loop / _ensure_beta)."""
    await asyncio.sleep(45)
    while True:
        try:
            stats = await _beta_backfill_once()
            if stats["remaining"] <= 0:
                delay = _BETA_BACKFILL_IDLE
            elif stats["processed"] == 0:
                delay = _BETA_BACKFILL_BACKOFF_SLEEP
            else:
                delay = _BETA_BACKFILL_PAUSE
            if stats["processed"] or stats["remaining"]:
                print(f"[beta-backfill] processed={stats['processed']} "
                      f"ok={stats['ok']} failed={stats['failed']} "
                      f"remaining={stats['remaining']}", flush=True)
        except Exception as e:
            log_error("beta-backfill-loop", repr(e))
            print(f"[beta-backfill] loop failed: {e!r}", flush=True)
            delay = _BETA_BACKFILL_BACKOFF_SLEEP
        _wstat("beta_backfill", next_run=time.time() + delay)
        await asyncio.sleep(delay)


def is_us_holding(code: str, market_map: dict) -> bool:
    """US holding per pingzhongdata market prefix (105/106/107) or US ISIN.

    Alpha tickers without a US prefix (e.g. India NSE names) are NOT US.
    """
    c = (code or "").strip().upper()
    if re.fullmatch(r"[A-Z]{2}[A-Z0-9]{9}\d", c):
        return c[:2] == "US"
    if re.fullmatch(r"\d{5,6}", c):
        return False
    if re.fullmatch(r"[A-Z][A-Z.\-]*", c):
        return market_map.get(c) in ("105", "106", "107")
    return False


async def compute_qdii_us() -> dict:
    qdii = await fetch_qdii_rows()
    sem = asyncio.Semaphore(5)  # keep upstream load low on the small VPS

    async def one(r):
        async with sem:
            hold, market_map = await asyncio.gather(
                fetch_holdings(r["code"]), fetch_stock_market_map(r["code"]))
        hs = hold["holdings"]
        total_w = sum(h["weight"] for h in hs)
        if not hs or total_w <= 0:
            return None
        if total_w < 5:
            return {"_low_coverage": True}
        if market_map is None:
            return None  # cannot classify reliably; skip rather than guess 0%
        us_w = sum(h["weight"] for h in hs if is_us_holding(h["code"], market_map))
        return {
            "code": r["code"], "name": r["name"],
            # absolute share: US weight as % of fund NAV (v1.4.0; was
            # relative to the disclosed top-10 total)
            "us_pct": round(us_w, 1),
            "coverage": round(total_w, 2), "y1": r["y1"],
            "report_label": hold["report_label"],
        }

    results = await asyncio.gather(*(one(r) for r in qdii))
    excluded_low_coverage = sum(1 for x in results if x and x.get("_low_coverage"))
    items = [x for x in results if x and not x.get("_low_coverage")]
    items.sort(key=lambda x: x["us_pct"], reverse=True)
    return {"updated_at": now_iso(), "total": len(qdii),
            "excluded_low_coverage": excluded_low_coverage, "items": items[:30]}


# Volatility / return-volatility-ratio boards (v1.4.0): four windows in
# trading days, computed in one pass per fund from the dividend-
# reinvested (复权) NAV series (lsjz history + _adjusted_nav_series);
# pingzhongdata DWJZ is the fallback when no history is available.
VOL_WINDOWS = {"1m": 20, "3m": 60, "6m": 120, "1y": 250}
# Per-window minimum daily-return counts; fewer -> fund skipped for that
# window only (other windows unaffected). Stops short-history new funds
# from topping long-window boards on a handful of samples.
VOL_MIN_RETS = {"1m": 15, "3m": 40, "6m": 80, "1y": 120}


def _parse_vol_windows(text: str):
    """Per-window {ret, vol, ratio} from Data_netWorthTrend.

    Fallback for fetch_vol_windows when no lsjz NAV history is
    available: DWJZ-based, so a dividend payer's ret reads low
    and its vol reads high here (008163 1y: -0.50% / 12.22 vs
    the reinvested +8.02% / 11.94).

    ret = (last NAV / first NAV - 1) * 100 over the last N+1 NAV points;
    vol = std of last N daily returns (equityReturn, %) x sqrt(250);
    ratio = ret / vol (None when vol is 0). A window with fewer than
    VOL_MIN_RETS daily returns is omitted."""
    m = re.search(r"Data_netWorthTrend\s*=\s*(\[.*?\]);", text, re.S)
    if not m:
        return None
    trend = json.loads(m.group(1))
    rets = [p.get("equityReturn") for p in trend if isinstance(p.get("equityReturn"), (int, float))]
    navs = [p.get("y") for p in trend if isinstance(p.get("y"), (int, float))]
    out = {}
    for label, n in VOL_WINDOWS.items():
        rs = rets[-n:]
        nv = navs[-(n + 1):]
        if len(rs) < VOL_MIN_RETS[label] or len(nv) < 2 or not nv[0]:
            continue
        mean = sum(rs) / len(rs)
        var = sum((x - mean) ** 2 for x in rs) / (len(rs) - 1)
        vol = round(math.sqrt(var) * math.sqrt(250), 2)
        ret = round((nv[-1] / nv[0] - 1) * 100, 2)
        ratio = round(ret / vol, 2) if vol > 0 else None
        out[label] = {"ret": ret, "vol": vol, "ratio": ratio, "points": len(rs)}
    return out or None


def _vol_windows_from_hist(hist):
    """Per-window {ret, vol, ratio} from lsjz NAV history with dividends.

    Same windows/minimums as _parse_vol_windows, but daily returns come
    from the dividend-reinvested (复权) series via _adjusted_nav_series:
    adj(first)=nav(first), adj(t)=adj(t-1)*(nav(t)+div(t))/nav(t-1).
    The old pingzhongdata path divided raw DWJZs, so a dividend payer's
    ex-dividend NAV drop read as a loss: its 1y ret understated the
    reinvested return (008163: -0.50% vs +8.02%) and its vol was
    inflated by the spurious drops. A fund that never pays dividends
    gets adj==nav, so its numbers are unchanged. Do NOT substitute
    累计净值 LJJZ ratios: LJJZ mixes in pre-window dividends
    (008163 LJJZ 1y gives +4.70%, not +8.02%).
    """
    adj = [a for _d, a in _adjusted_nav_series(hist)]
    if len(adj) < 2 or any(not a for a in adj):
        return None
    rets = [(adj[i] / adj[i - 1] - 1) * 100 for i in range(1, len(adj))]
    out = {}
    for label, n in VOL_WINDOWS.items():
        rs = rets[-n:]
        av = adj[-(n + 1):]
        if len(rs) < VOL_MIN_RETS[label] or len(av) < 2 or not av[0]:
            continue
        mean = sum(rs) / len(rs)
        var = sum((x - mean) ** 2 for x in rs) / (len(rs) - 1)
        vol = round(math.sqrt(var) * math.sqrt(250), 2)
        ret = round((av[-1] / av[0] - 1) * 100, 2)
        ratio = round(ret / vol, 2) if vol > 0 else None
        out[label] = {"ret": ret, "vol": vol, "ratio": ratio, "points": len(rs)}
    return out or None


async def fetch_vol_windows(code: str):
    """Vol windows from the dividend-reinvested series when lsjz NAV
    history (with FHFCZ dividends, 24h DB cache) is available; falls
    back to the pingzhongdata DWJZ parse when it is not, so a fund is
    never dropped from the board for lack of dividend data. 300 NAV
    days cover the longest (1y / 250-trading-day) window. Each window
    is stamped "adjusted": True on the reinvested path, False on the
    DWJZ fallback — pingzhongdata carries no dividend data, so the
    fallback cannot be reinvested; the board labels those rows 未含分红
    instead of silently mixing calibers."""
    try:
        hist = await fetch_nav_history_detail(code, 300)
    except Exception:
        hist = []
    if hist:
        w = await asyncio.to_thread(_vol_windows_from_hist, hist)
        if w:
            for m in w.values():
                m["adjusted"] = True
            return w
    text = await fetch_pingzhong_text(code)
    # regex/JSON over the full NAV history: keep it off the event loop
    w = await asyncio.to_thread(_parse_vol_windows, text)
    if w:
        for m in w.values():
            m["adjusted"] = False
    return w


async def compute_vol2(cat: str = "all") -> dict:
    """Volatility + return/volatility-ratio boards (v1.4.0): pool = union
    of the top-30 funds of each returns period (daily/1w/1m/3m/6m/1y/ytd),
    deduplicated; each pool fund gets per-window (1m/3m/6m/1y) ret/vol/ratio
    metrics. Sorting/filtering happens per request in the endpoints, so the
    cached payload keeps every pool fund that has at least one window.
    cat restricts the pool to one fund category's returns board (v1.4.0)."""
    ret_key = "returns_all" if cat == "all" else f"returns_{cat}"
    payload, _stale = await _get_or_compute(
        ret_key, RETURNS_TTL, lambda cat=cat: _compute_returns_payload(cat))
    rows = payload["rows"]
    pool = {}  # code -> {"row": returns row, "periods_hit": [period, ...]}
    for period, field in PERIOD_FIELDS.items():
        top = sorted(rows, key=lambda r: (r[field] is None, -(r[field] or 0)))[:30]
        for r in top:
            entry = pool.setdefault(r["code"], {"row": r, "periods_hit": []})
            entry["periods_hit"].append(period)
    sem = asyncio.Semaphore(5)  # keep upstream load low on the small VPS

    async def one(code, entry):
        async with sem:
            try:
                w = await fetch_vol_windows(code)
            except Exception:
                w = None
        if not w:
            return None
        r = entry["row"]
        return {"code": code, "name": r["name"], "w": w,
                "y1": r["y1"], "periods_hit": entry["periods_hit"],
                "adjusted": next(iter(w.values())).get("adjusted", True)}

    results = await asyncio.gather(*(one(c, e) for c, e in pool.items()))
    items = [x for x in results if x]
    return {"updated_at": now_iso(), "cat": cat, "total": len(pool),
            "pool_size": len(pool), "items": items}


# Per-board locks: a user request arriving while a board is being computed
# (by pre-warm or another request) waits for that result instead of
# starting a duplicate multi-minute computation.
_rank_locks: dict = {}


def _rank_lock(key: str) -> asyncio.Lock:
    lock = _rank_locks.get(key)
    if lock is None:
        lock = _rank_locks[key] = asyncio.Lock()
    return lock


# Typical full-compute durations in seconds (measured) for warming ETAs.
_RANK_ETA = {"returns_all": 100, "vol_top_v2": 200, "qdii_us_v3": 240,
             "returns_gp": 60, "returns_hh": 80, "returns_zq": 60,
             "returns_zs": 60, "returns_qdii": 60, "returns_fof": 60,
             "vol_gp_v1": 200, "vol_hh_v1": 200, "vol_zq_v1": 200,
             "vol_zs_v1": 200, "vol_qdii_v1": 200, "vol_fof_v1": 200,
             "vol3_top": 200, "vol3_gp": 200, "vol3_hh": 200, "vol3_zq": 200,
             "vol3_zs": 200, "vol3_qdii": 200, "vol3_fof": 200,
             "sector_flow": 30, "sector_flow_concept": 30,
             "stock_flow": 30}
# In-memory per-board compute state: {"state": "computing", "started_at": epoch}
_rank_state: dict = {}
_rank_tasks: dict = {}


def _rank_mark_computing(key: str):
    _rank_state[key] = {"state": "computing", "started_at": time.time()}


def _rank_mark_idle(key: str):
    _rank_state[key] = {"state": "idle", "started_at": None}


async def _compute_returns_payload(cat: str = "all") -> dict:
    rows = await fetch_returns_all(cat)
    return {"rows": rows, "updated_at": now_iso(), "cat": cat}


async def _get_or_compute(key: str, ttl: int, compute) -> tuple:
    """Return (payload, stale) for a ranking board, computing under a per-key
    lock when the cache is missing/stale. Raises only when there is no cached
    payload at all and computation fails. Cache reads/writes (the returns
    payload is ~20k rows) run in a thread to keep the event loop responsive."""
    payload, fetched_at = await asyncio.to_thread(rank_cache_get, key)
    if payload is not None and _cache_fresh(fetched_at, ttl):
        return payload, False
    async with _rank_lock(key):
        payload, fetched_at = await asyncio.to_thread(rank_cache_get, key)
        if payload is not None and _cache_fresh(fetched_at, ttl):
            return payload, False
        _rank_mark_computing(key)
        try:
            payload = await compute()
            await asyncio.to_thread(rank_cache_set, key, payload)
            return payload, False
        except Exception:
            if payload is not None:
                return payload, True
            raise
        finally:
            _rank_mark_idle(key)


async def _rank_compute_bg(key: str, ttl: int, compute):
    try:
        await _get_or_compute(key, ttl, compute)
    except Exception as e:
        log_error(f"rank:{key}", f"background compute failed: {e!r}")
        print(f"[rank] {key}: background compute failed: {e!r}", flush=True)


def _ensure_rank_task(key: str, ttl: int, compute):
    task = _rank_tasks.get(key)
    if task is None or task.done():
        _rank_tasks[key] = asyncio.create_task(_rank_compute_bg(key, ttl, compute))


async def _board_payload(key: str, ttl: int, compute):
    """(payload, stale) if data can be served now, else None (warming).

    Fresh cache -> serve. Stale cache -> serve immediately and refresh in
    the background. No cache -> start background compute; caller sends 202.
    """
    payload, fetched_at = await asyncio.to_thread(rank_cache_get, key)
    if payload is not None and _cache_fresh(fetched_at, ttl):
        return payload, False
    _ensure_rank_task(key, ttl, compute)
    if payload is not None:
        return payload, True
    return None


def _warming_response(key: str) -> JSONResponse:
    st = _rank_state.get(key) or {}
    started = st.get("started_at") or time.time()
    eta = max(10, int(_RANK_ETA[key] - (time.time() - started)))
    return JSONResponse(status_code=202, content={
        "warming": True, "board": key, "eta_seconds": eta, "started_at": started,
    })


def _rank_boards() -> list:
    """每小时预热的排行榜清单（key, TTL, compute）。

    运行时组装：资金流三榜的 compute 定义在本函数之后（板块资金流
    双源段），模块级清单引用不到。资金流 TTL 只有 60/300s，每小时
    预热保证缓存不至于停在数周前、无人打开也能验双源切换；盘中
    打开仍走 _board_payload 的 stale 先行+后台刷新。东财静默期
    _compute_sector_flow 直接切腾讯、不发东财请求，不拖慢预热。
    """
    return [
        ("returns_all", RETURNS_TTL, _compute_returns_payload),
        ("vol3_top", VOL_TTL, compute_vol2),
        ("qdii_us_v3", QDII_US_TTL, compute_qdii_us),
        ("sector_flow", SECTOR_FLOW_TTL,
         lambda: _compute_sector_flow("industry")),
        ("sector_flow_concept", SECTOR_FLOW_TTL,
         lambda: _compute_sector_flow("concept")),
        ("stock_flow", STOCK_FLOW_TTL, _compute_stock_flow),
    ]


async def _rank_warm_loop():
    """Background pre-warm: after a short startup delay, warm each ranking
    cache that is missing/stale, one board at a time, then re-check hourly
    so cache expiry never lands on a user request."""
    await asyncio.sleep(5 + random.uniform(0, 10))  # let the server start answering requests first
    while True:
        for key, ttl, compute in _rank_boards():
            try:
                payload, fetched_at = await asyncio.to_thread(rank_cache_get, key)
                if payload is not None and _cache_fresh(fetched_at, ttl):
                    print(f"[rank-warm] {key}: cache fresh, skip", flush=True)
                    continue
                print(f"[rank-warm] {key}: warming...", flush=True)
                t0 = time.time()
                _, stale = await _get_or_compute(key, ttl, compute)
                dt = time.time() - t0
                if stale:
                    log_error(f"rank-warm:{key}",
                              "compute failed, kept stale cache")
                    print(f"[rank-warm] {key}: compute failed, kept stale cache ({dt:.1f}s)", flush=True)
                else:
                    print(f"[rank-warm] {key}: done in {dt:.1f}s", flush=True)
            except Exception as e:
                log_error(f"rank-warm:{key}", repr(e))
                print(f"[rank-warm] {key}: failed: {e!r}", flush=True)
        # Next run at :07 past the hour (+0-120s jitter), not on the
        # hour: ranking boards share the hour boundary with other jobs.
        now = datetime.now(CN_TZ)
        nxt = (now + timedelta(hours=1)).replace(minute=7, second=0, microsecond=0)
        delay = max(60.0, (nxt - now).total_seconds() + random.uniform(0, 120))
        _wstat("rank_warm", last_run=time.time(),
               last_result="hourly board check done",
               next_run=time.time() + delay)
        await asyncio.sleep(delay)


# ---------------------------------------------------------------- ranking prewarm backfill (v1.4.2)
# Funds shown in the rankings get the same data treatment as watchlist
# funds, backfilled slowly in the background: holdings, NAV, stock
# position, fund type, daily klines, β calibration (credibility) and
# today's minute trends — so a customer who adds a ranking fund to their
# pool sees valuation + credibility immediately. Risk controls: strictly
# sequential (one fund at a time), rate-limited by PREWARM_PER_MIN
# (default 1/min), per-fund failure backoff, and the worker pauses
# 30 min after 3 consecutive upstream failures so it can never hammer
# Eastmoney into throttling the server IP.
PREWARM_SYNC_INTERVAL = 600      # re-scan ranking caches for new entrants
PREWARM_MAX_ATTEMPTS = 10        # -> status 'failed' (retried daily)
PREWARM_FAIL_PAUSE = 1800        # pause after consecutive failures
_prewarm_paused_until = 0.0
_prewarm_consec_fail = 0


# Cache of ranking-board pool codes by rank_cache key (2026-12-02 memory
# fix): the 10-minute prewarm sync used to json.loads ~33MB of board JSON
# every tick just to take each board's top-30. A board payload is now only
# re-parsed when its fetched_at changed (boards recompute at most every
# 12h). The value is ONE comma-joined string per board, not a set of
# ~200 small strings: measured 2026-12-02, keeping the small strings
# alive pinned ~13MB of CPython arenas (RSS 68MB vs 55MB without the
# cache), while a single >512B string is a plain malloc block and pins
# nothing. key -> (fetched_at, "code,code,...")
_prewarm_pool_cache: dict = {}


def _prewarm_pool_codes() -> set:
    """Union of fund codes currently shown across all ranking boards,
    derived from cached board payloads only (no upstream calls):
    returns boards contribute each period's top-30 per category,
    vol/ratio boards their whole pool, qdii-us its top-30 list.
    Plus every fund any customer has in their watchlist (v1.5.0):
    a customer's own funds get prewarmed first so their detail page
    opens instantly.
    Board payloads are only re-parsed when their fetched_at changed;
    unchanged boards reuse the cached code set (2026-12-02 memory fix)."""
    codes = set()
    with db() as conn:
        rows = conn.execute("SELECT key, payload, fetched_at FROM rank_cache").fetchall()
        codes.update(r[0] for r in conn.execute(
            "SELECT DISTINCT fund_code FROM user_funds").fetchall())
    seen_keys = set()
    for r in rows:
        key = r["key"]
        fetched_at = r["fetched_at"]
        seen_keys.add(key)
        cached = _prewarm_pool_cache.get(key)
        if cached is not None and cached[0] == fetched_at:
            if cached[1]:
                codes.update(cached[1].split(","))
            continue
        try:
            payload = json.loads(r["payload"])
        except Exception:
            # Corrupt payload: remember it as empty so it is not re-parsed
            # every 10 min; a rewrite bumps fetched_at and re-parses.
            _prewarm_pool_cache[key] = (fetched_at, "")
            continue
        key_codes = set()
        if key.startswith("returns_"):
            all_rows = payload.get("rows") or []
            for field in PERIOD_FIELDS.values():
                top = sorted(all_rows,
                             key=lambda x: (x.get(field) is None, -(x.get(field) or 0)))[:30]
                key_codes.update(x["code"] for x in top if x.get("code"))
        elif key.startswith("vol3_") or key == "qdii_us_v3":
            key_codes.update(x["code"] for x in (payload.get("items") or []) if x.get("code"))
        _prewarm_pool_cache[key] = (fetched_at, ",".join(sorted(key_codes)))
        codes.update(key_codes)
    # Drop boards that left rank_cache so stale codes cannot linger.
    for stale in set(_prewarm_pool_cache) - seen_keys:
        del _prewarm_pool_cache[stale]
    return codes


def _prewarm_sync_pool() -> int:
    """Insert ranking-pool codes missing from prewarm_queue as pending.
    Ranking funds are SECOND priority (priority 0): the customer's own
    watchlist funds are priority 1 and always go first (v1.5.0). New
    ranking entrants no longer jump the queue. Rows already queued at
    priority 1 that are not in any watchlist are demoted to 0, so an
    old ranking backlog cannot starve a customer's fund. Funds that
    leave the rankings keep their queued/done state."""
    codes = _prewarm_pool_codes()
    if not codes:
        return 0
    now = time.time()
    with db() as conn:
        have = {r[0] for r in conn.execute("SELECT fund_code FROM prewarm_queue").fetchall()}
        new = [c for c in codes if c not in have]
        if new:
            conn.executemany(
                "INSERT OR IGNORE INTO prewarm_queue(fund_code, status, priority, attempts, updated_at) "
                "VALUES(?, 'pending', 0, 0, ?)",
                [(c, now) for c in new])
        conn.execute(
            "UPDATE prewarm_queue SET priority=0 WHERE priority=1 AND status='pending' "
            "AND fund_code NOT IN (SELECT fund_code FROM user_funds)")
    return len(new)


def _prewarm_counts() -> dict:
    with db() as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM prewarm_queue GROUP BY status").fetchall()
    counts = {"done": 0, "pending": 0, "failed": 0}
    for r in rows:
        counts[r["status"]] = r["n"]
    counts["total"] = sum(counts.values())
    return counts


def _prewarm_next_code() -> Optional[str]:
    """Highest-priority pending fund whose failure backoff has elapsed.
    Backoff grows with attempts (60s x attempts, cap 30 min); 'failed'
    funds become eligible again after a day."""
    now = time.time()
    with db() as conn:
        rows = conn.execute(
            "SELECT fund_code, status, attempts, updated_at FROM prewarm_queue "
            "WHERE status IN ('pending', 'failed') "
            "ORDER BY priority DESC, attempts ASC, updated_at ASC").fetchall()
    for r in rows:
        if r["status"] == "failed":
            if now - r["updated_at"] >= 86400:
                return r["fund_code"]
            continue
        if now - r["updated_at"] >= min(1800, 60 * r["attempts"]):
            return r["fund_code"]
    return None


async def _prewarm_one(code: str):
    """Warm every cache a watchlist fund would get, for one ranking fund.
    Raises on upstream failure (caller counts it); β row existence is
    the done criterion (n=0 negative-cache rows count as done)."""
    hold = await fetch_holdings(code)
    if hold.get("stale") and not hold["holdings"]:
        raise RuntimeError(f"holdings unavailable for {code}")
    await fetch_nav(code)               # nav_cache (raises 502 if upstream down & no cache)
    await fetch_stock_position(code)    # fund_stock_position (never raises)
    ftype = await fetch_fund_type(code) or ""   # fund_type_cache
    # An n=0 β row only counts as done for funds that are definitively
    # skipped (MRF / bond / money / no stock holdings). For an equity
    # fund, n=0 usually means daily klines failed upstream (throttle),
    # so treat it as a failure and retry with backoff instead of
    # marking the fund done with no credibility forever.
    coverage = sum(h["weight"] for h in hold["holdings"])
    is_bond = _is_bond_proxy_ftype(ftype)
    definitive_skip = (_is_mrf_code(code) or "货币" in ftype
                       or (coverage <= 0 and not is_bond))

    def _beta_usable(row):
        if is_bond:
            # Bond done criterion: a fresh fund_bond_beta row (any n;
            # <40 pairs stores alpha/beta NULL by design).
            ts = _beta_updated_ts(_bond_beta_row(code))
            return ts is not None and time.time() - ts < BETA_TTL
        ts = _beta_updated_ts(row)
        return (ts is not None and time.time() - ts < BETA_TTL
                and (row["n"] > 0 or definitive_skip))

    if not _beta_usable(_beta_row(code)):
        t = _beta_tasks.get(code)
        if t is not None and not t.done():
            await t  # a lazy β compute is already running; don't duplicate it
        if not _beta_usable(_beta_row(code)):
            await compute_fund_beta(code)   # fills stock_daily_cache + fund_beta
    # Today's minute trends for the curve (best effort; per-secid
    # backoffs inside fetch_holding_trends keep upstream load bounded).
    mmap = await fetch_stock_market_map(code)
    date_str = datetime.now(CN_TZ).strftime("%Y-%m-%d")
    for h in hold["holdings"]:
        if h["weight"]:
            await fetch_holding_trends(h["code"], mmap, date_str, h.get("name"), h.get("market"))
    # Holder-count library (v1.5.0): ranking funds join the library
    # as they are backfilled; best effort, never fails the prewarm.
    try:
        await fetch_fund_holders(code)
    except Exception:
        pass
    if is_bond:
        if _bond_beta_row(code) is None:
            raise RuntimeError(
                f"bond beta row missing after compute for {code}")
        return
    row = _beta_row(code)
    if row is None:
        raise RuntimeError(f"beta row missing after compute for {code}")
    if row["n"] == 0 and not definitive_skip:
        raise RuntimeError(f"beta pairs empty for {code} (upstream data missing?)")


_prewarm_inflight = set()


async def _prewarm_one_guarded(code: str):
    """Run _prewarm_one once for a code, skipping while another run for
    the same code is in flight (the slow loop and the watchlist-add
    fast path share this). Marks the queue row done/failed exactly
    like the loop used to; never raises."""
    global _prewarm_paused_until, _prewarm_consec_fail
    if code in _prewarm_inflight:
        return
    _prewarm_inflight.add(code)
    try:
        _wstat("prewarm", current=code)
        try:
            await _prewarm_one(code)
            _prewarm_consec_fail = 0
            with db() as conn:
                conn.execute(
                    "UPDATE prewarm_queue SET status='done', updated_at=? WHERE fund_code=?",
                    (time.time(), code))
            _wstat("prewarm", current=None, last_run=time.time(),
                   last_result=f"done {code}")
        except Exception as e:
            _prewarm_consec_fail += 1
            log_error("prewarm", f"{code}: {e!r}")
            _wstat("prewarm", current=None, last_run=time.time(),
                   last_result=f"failed {code}: {e!r}")
            with db() as conn:
                conn.execute(
                    "UPDATE prewarm_queue SET attempts=attempts+1, updated_at=?, "
                    "status=CASE WHEN attempts+1>=? THEN 'failed' ELSE 'pending' END "
                    "WHERE fund_code=?",
                    (time.time(), PREWARM_MAX_ATTEMPTS, code))
            print(f"[prewarm] {code} failed "
                  f"({_prewarm_consec_fail} consecutive): {e!r}", flush=True)
            if _prewarm_consec_fail >= 3:
                _prewarm_paused_until = time.time() + PREWARM_FAIL_PAUSE
                _prewarm_consec_fail = 0
                print(f"[prewarm] pausing {PREWARM_FAIL_PAUSE}s after "
                      f"consecutive failures", flush=True)
    finally:
        _prewarm_inflight.discard(code)


async def _prewarm_loop():
    """Slow sequential backfill of ranking-fund data (v1.4.2). One fund
    at a time at PREWARM_PER_MIN (default 1/min) + jitter; pauses 30 min
    after 3 consecutive failures. Never blocks estimates/first paint."""
    if not PREWARM_ENABLED:
        print("[prewarm] disabled (PREWARM_ENABLED=0)", flush=True)
        return
    await asyncio.sleep(20 + random.uniform(0, 10))
    interval = 60.0 / PREWARM_PER_MIN
    last_sync = 0.0
    queue_empty = True  # until the first pool sync lands, re-check every minute
    while True:
        try:
            if time.time() < _prewarm_paused_until:
                await asyncio.sleep(min(60, _prewarm_paused_until - time.time()))
                continue
            sync_gap = 60 if queue_empty else PREWARM_SYNC_INTERVAL
            if time.time() - last_sync >= sync_gap:
                last_sync = time.time()
                n_new = await asyncio.to_thread(_prewarm_sync_pool)
                if n_new:
                    queue_empty = False
                    print(f"[prewarm] pool sync: {n_new} new funds queued", flush=True)
            code = await asyncio.to_thread(_prewarm_next_code)
            if code is None:
                _wstat("prewarm", current=None, last_run=time.time(),
                       last_result="queue empty / all in backoff")
                await asyncio.sleep(60)
                continue
            await _prewarm_one_guarded(code)
            counts = await asyncio.to_thread(_prewarm_counts)
            print(f"[prewarm] done {counts['done']}/{counts['total']} "
                  f"pending {counts['pending']} failed {counts['failed']}", flush=True)
        except Exception as e:
            log_error("prewarm", f"loop: {e!r}")
            _wstat("prewarm", current=None, last_run=time.time(),
                   last_result=f"loop failed: {e!r}")
            print(f"[prewarm] loop failed: {e!r}", flush=True)
        await asyncio.sleep(interval * random.uniform(0.9, 1.1))


@app.get("/api/admin/prewarm")
def admin_prewarm(session: Optional[str] = Cookie(default=None)):
    require_admin(session)
    counts = _prewarm_counts()
    paused = time.time() < _prewarm_paused_until
    return {"enabled": PREWARM_ENABLED, "per_min": PREWARM_PER_MIN,
            "total": counts["total"], "done": counts["done"],
            "pending": counts["pending"], "failed": counts["failed"],
            "paused": paused,
            "paused_until": (datetime.fromtimestamp(
                _prewarm_paused_until, timezone.utc).isoformat() if paused else None)}


_BOARD_LABELS = {
    "returns_all": "涨幅榜（全部）", "returns_gp": "涨幅榜（股票）",
    "returns_hh": "涨幅榜（混合）", "returns_zq": "涨幅榜（债券）",
    "returns_zs": "涨幅榜（指数）", "returns_qdii": "涨幅榜（QDII）",
    "returns_fof": "涨幅榜（FOF）",
    "vol3_top": "波动率/收益波动比池（全部）", "vol3_gp": "波动率池（股票）",
    "vol3_hh": "波动率池（混合）", "vol3_zq": "波动率池（债券）",
    "vol3_zs": "波动率池（指数）", "vol3_qdii": "波动率池（QDII）",
    "vol3_fof": "波动率池（FOF）",
    "qdii_us_v3": "美股占比榜",
    "sector_flow": "板块资金流（行业）",
    "sector_flow_concept": "板块资金流（概念）",
    "stock_flow": "个股资金流",
}


def _board_ttl(key: str) -> Optional[int]:
    if key.startswith("returns_"):
        return RETURNS_TTL
    if key.startswith("vol3_"):
        return VOL_TTL
    if key == "qdii_us_v3":
        return QDII_US_TTL
    if key in ("sector_flow", "sector_flow_concept"):
        return SECTOR_FLOW_TTL
    if key == "stock_flow":
        return STOCK_FLOW_TTL
    return None


_FILE_TREE_SKIP = {"venv", "__pycache__", ".git"}
_FILE_TREE_MAX = 500    # entry cap so the payload can never explode


def _system_files() -> dict:
    """Directory tree of the system dir (BASE_DIR) with real byte sizes
    for the admin 系统状态 page (v1.4.6). Skips venv/__pycache__/.git,
    caps at _FILE_TREE_MAX entries. Dir size = recursive total of the
    entries included. Returns {tree, total_entries, truncated}."""
    counter = {"n": 0, "truncated": False}

    def walk(path: Path, rel: str) -> dict:
        node = {"name": path.name, "path": rel, "is_dir": True,
                "size": 0, "children": []}
        try:
            entries = sorted(path.iterdir(),
                             key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError:
            return node
        for p in entries:
            if counter["n"] >= _FILE_TREE_MAX:
                counter["truncated"] = True
                break
            if p.name in _FILE_TREE_SKIP:
                continue
            counter["n"] += 1
            child_rel = f"{rel}/{p.name}" if rel else p.name
            if p.is_dir() and not p.is_symlink():
                child = walk(p, child_rel)
                node["children"].append(child)
                node["size"] += child["size"]
            else:
                try:
                    size = p.stat().st_size
                except OSError:
                    size = 0
                node["children"].append({
                    "name": p.name, "path": child_rel, "is_dir": False,
                    "size": size, "children": []})
                node["size"] += size
        return node

    tree = walk(BASE_DIR, "")
    tree["name"] = BASE_DIR.name
    return {"tree": tree, "total_entries": counter["n"],
            "truncated": counter["truncated"]}


@app.get("/api/admin/data-sources")
def admin_data_sources(session: Optional[str] = Cookie(default=None)):
    """上游接口统一管理状态（管理页「上游接口」区）：每源一行——当前量/
    预算、有效预算/并发（降速/低频接回后）、健康、熔断/静默状态、
    最近成功/失败与失败原因。登记表与状态同源 upstream_registry；
    成功/失败计数为进程内累计（重启清零），静默状态落库跨重启。
    `sources`（扁平）与 `groups` 旧字段保留兼容。"""
    require_admin(session)
    snap = {row["key"]: row for row in _upstream_manager.snapshot()}
    by_key = {}
    items = []
    for spec in _upstream_reg.SPECS:
        row = snap[spec.key]
        unconfigured = (spec.key.startswith("fuyao_") and not FUYAO_ENABLED) \
            or (spec.key == "ocrspace" and not OCRSPACE_API_KEY)
        if unconfigured:
            status = "未配置"
        elif not row["success_count"] and not row["fail_count"]:
            status = "无记录"
        elif (row["last_ok"] or 0) >= (row["last_fail"] or 0):
            status = "成功"
        else:
            status = "失败"
        item = {
            "key": spec.key, "name": spec.name, "provider": spec.provider,
            "purpose": spec.purpose, "role": spec.role,
            "last_status": status,
            "last_time": _iso(max(row["last_ok"] or 0,
                                  row["last_fail"] or 0) or None),
            "last_error": row["last_error"] if status == "失败" else None,
            "success_count": row["success_count"],
            "fail_count": row["fail_count"],
            # 统一管理字段
            "health": "未配置" if unconfigured else row["health"],
            "budget_per_min": row["budget_per_min"],
            "eff_per_min": row["eff_per_min"],
            "used_last_min": row["used_last_min"],
            "concurrency": row["concurrency"],
            "eff_concurrency": row["eff_concurrency"],
            "in_flight": row["in_flight"],
            "breaker_fails": row["breaker_fails"],
            "breaker_secs": row["breaker_secs"],
            "breaker_until": _iso(row["breaker_until"]),
            "throttle_level": row["throttle_level"],
            "silence_state": row["silence_state"],
            "silence_until": _iso(row["silence_until"]),
            "fail_rate_5m": row["fail_rate_5m"],
            "consec_fail": row["consec_fail"],
            "last_ok": _iso(row["last_ok"]),
            "last_fail": _iso(row["last_fail"]),
            "last_fail_error": row["last_error"],
        }
        by_key[spec.key] = item
        items.append(item)
    groups = []
    for gname, keys in _SOURCE_GROUPS:
        members = [by_key[k] for k in keys if k in by_key]
        # group status over sources that actually ran （未配置 excluded):
        # any success -> 正常； failures only -> 异常； nothing ran -> 无记录
        ran = [m for m in members if m["last_status"] in ("成功", "失败")]
        if any(m["last_status"] == "成功" for m in ran):
            gstatus = "正常"
        elif ran:
            gstatus = "异常"
        else:
            gstatus = "无记录"
        groups.append({
            "group": gname,
            "has_fallback": any(m["role"] == "兜底" for m in members),
            "group_status": gstatus,
            "sources": members,
        })
    return {"version": APP_VERSION, "now": _iso(time.time()),
            "data_flow_ok": _data_flow_ok(), "fuyao_configured": FUYAO_ENABLED,
            "sources": items, "groups": groups}


_admin_stats_cache: dict = {}


@app.get("/api/admin/system-status")
def admin_system_status(session: Optional[str] = Cookie(default=None)):
    """Full system visibility for the admin 系统状态 page (v1.4.3):
    DB fund-data stats, background worker state, upcoming scheduled
    tasks, and the last 24h of recorded system errors."""
    require_admin(session)
    now = time.time()
    today_cn = datetime.now(CN_TZ).strftime("%Y-%m-%d")
    # DB count stats cached 60s (2026-12-24: a dozen COUNT scans,
    # incl. two full stock_daily_cache scans, ~5s per page open).
    # Boards/errors/workers below stay live; prewarm counts too.
    cached_stats = _admin_stats_cache.get("stats")
    if (cached_stats is not None
            and _admin_stats_cache.get("db") == str(DB_PATH)
            and now - _admin_stats_cache.get("at", 0) < 60):
        stats = dict(cached_stats)
        stats["prewarm"] = _prewarm_counts()
        with db() as conn:
            board_rows = conn.execute(
                "SELECT key, fetched_at FROM rank_cache ORDER BY key").fetchall()
            err_groups = conn.execute(
                "SELECT source, COUNT(*) AS n, MAX(ts) AS last_ts "
                "FROM system_errors WHERE ts>=? GROUP BY source "
                "ORDER BY n DESC, last_ts DESC", (now - 86400,)).fetchall()
            err_latest = conn.execute(
                "SELECT ts, source, message FROM system_errors WHERE ts>=? "
                "ORDER BY ts DESC LIMIT 50", (now - 86400,)).fetchall()
    else:
        with db() as conn:
          def one(sql, args=()):
              r = conn.execute(sql, args).fetchone()
              return r[0] if r and r[0] is not None else 0

          stats = {
              "users": one("SELECT COUNT(*) FROM users"),
              "watchlist_funds": one(
                  "SELECT COUNT(DISTINCT fund_code) FROM user_funds"),
              "watchlist_rows": one("SELECT COUNT(*) FROM user_funds"),
              "holdings_cached": one("SELECT COUNT(*) FROM holdings_cache"),
              "nav_cached": one("SELECT COUNT(*) FROM nav_cache"),
              "beta_ok": one("SELECT COUNT(*) FROM fund_beta WHERE n>0"),
              "beta_skip": one("SELECT COUNT(*) FROM fund_beta WHERE n=0"),
              "bond_beta_ok": one(
                  "SELECT COUNT(*) FROM fund_bond_beta WHERE n>0"),
              "beta_last_at": _iso(one(
                  "SELECT MAX(updated_at) FROM fund_beta")),
              "stock_position_cached": one(
                  "SELECT COUNT(*) FROM fund_stock_position"),
              "fund_type_cached": one("SELECT COUNT(*) FROM fund_type_cache"),
              "daily_stocks": one(
                  "SELECT COUNT(DISTINCT secid) FROM stock_daily_cache"),
              "daily_rows": one("SELECT COUNT(*) FROM stock_daily_cache"),
              "trends_rows": one("SELECT COUNT(*) FROM stock_trends_cache"),
              "trends_today": one(
                  "SELECT COUNT(*) FROM stock_trends_cache WHERE date=?",
                  (today_cn,)),
              "industry_cached": one(
                  "SELECT COUNT(*) FROM stock_industry WHERE industry IS NOT NULL"),
              "prewarm": _prewarm_counts(),
          }
          board_rows = conn.execute(
              "SELECT key, fetched_at FROM rank_cache ORDER BY key").fetchall()
          err_groups = conn.execute(
              "SELECT source, COUNT(*) AS n, MAX(ts) AS last_ts "
              "FROM system_errors WHERE ts>=? GROUP BY source "
              "ORDER BY n DESC, last_ts DESC", (now - 86400,)).fetchall()
          err_latest = conn.execute(
              "SELECT ts, source, message FROM system_errors WHERE ts>=? "
              "ORDER BY ts DESC LIMIT 50", (now - 86400,)).fetchall()
        _admin_stats_cache.update(at=now, db=str(DB_PATH),
                                  stats={k: v for k, v in stats.items()
                                         if k != "prewarm"})

    # Boards: every cached board + the hourly-warmed ones (incl.
    # 资金流三榜) even when not yet computed.
    boards = []
    seen_keys = set()
    for r in board_rows:
        key, fetched_at = r["key"], r["fetched_at"]
        seen_keys.add(key)
        ttl = _board_ttl(key)
        nxt = None
        if ttl:
            try:
                nxt = (datetime.fromisoformat(fetched_at)
                       + timedelta(seconds=ttl)).isoformat()
            except Exception:
                nxt = None
        boards.append({
            "key": key, "label": _BOARD_LABELS.get(key, key),
            "ready": True,
            "fresh": _cache_fresh(fetched_at, ttl) if ttl else None,
            "fetched_at": fetched_at, "next_refresh": nxt,
            "computing": (_rank_state.get(key) or {}).get("state") == "computing",
        })
    for key, _ttl, _compute in _rank_boards():
        if key not in seen_keys:
            boards.append({
                "key": key, "label": _BOARD_LABELS.get(key, key),
                "ready": False, "fresh": False, "fetched_at": None,
                "next_refresh": None,
                "computing": (_rank_state.get(key) or {}).get("state") == "computing",
            })

    # Workers (in-memory status + derived values).
    def _w(name):
        st = _worker_status.get(name) or {}
        return {"last_run": _iso(st.get("last_run")),
                "last_result": st.get("last_result"),
                "next_run": _iso(st.get("next_run"))}

    counts = stats["prewarm"]
    paused = now < _prewarm_paused_until
    eta_seconds = None
    if PREWARM_ENABLED and counts["pending"] > 0:
        eta_seconds = counts["pending"] / PREWARM_PER_MIN * 60
        if paused:
            eta_seconds += max(0.0, _prewarm_paused_until - now)
    pw = _w("prewarm")
    pw.update({
        "enabled": PREWARM_ENABLED, "per_min": PREWARM_PER_MIN,
        "current": (_worker_status.get("prewarm") or {}).get("current"),
        "counts": counts, "paused": paused,
        "paused_until": _iso(_prewarm_paused_until) if paused else None,
        "eta_seconds": int(eta_seconds) if eta_seconds is not None else None,
        "eta_at": _iso(now + eta_seconds) if eta_seconds is not None else None,
        "next_code": _prewarm_next_code(),
    })
    backups = _list_backups()
    bk = _w("backup")
    bk["last_backup_at"] = backups[0]["created_at"] if backups else None
    bt = _w("beta")
    bt["last_beta_at"] = stats["beta_last_at"]
    workers = {
        "prewarm": pw,
        "quote_warm": _w("quote_warm"),
        "est_warm": _w("est_warm"),
        "etf_flow": _w("etf_flow"),
        "barometer": _w("barometer"),
        "trends_warm": _w("trends_warm"),
        "rank_warm": _w("rank_warm"),
        "backup": bk,
        "beta": bt,
    }

    # Upcoming tasks, soonest first.
    now_cn = datetime.now(CN_TZ)
    next_midnight = (now_cn + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    next_beta = now_cn.replace(hour=15, minute=35, second=0, microsecond=0)
    if next_beta <= now_cn:
        next_beta += timedelta(days=1)
    next_tasks = []
    if PREWARM_ENABLED:
        next_tasks.append({
            "name": "排行榜预热补全",
            "at": _iso(_prewarm_paused_until) if paused else _iso(now),
            "detail": ("暂停中，恢复后继续" if paused else
                       (f"下一只 {pw['next_code']}" if pw["next_code"]
                        else "队列已空/等待退避")),
        })
    next_tasks.append({"name": "每日自动备份",
                       "at": next_midnight.astimezone(timezone.utc).isoformat(),
                       "detail": "每天 00:00（北京时间），保留最近 10 份"})
    next_tasks.append({"name": "β 每日重算",
                       "at": next_beta.astimezone(timezone.utc).isoformat(),
                       "detail": "每天 15:35（北京时间）重算自选基金 β/可信度"})
    for wname, label in (("quote_warm", "行情预热"), ("trends_warm", "分时预热"),
                         ("rank_warm", "榜单预热检查")):
        nxt_run = workers[wname]["next_run"]
        if nxt_run:
            next_tasks.append({"name": label, "at": nxt_run, "detail": "后台循环"})
    for b in boards:
        if b["next_refresh"]:
            next_tasks.append({"name": f"榜单刷新 · {b['label']}",
                               "at": b["next_refresh"],
                               "detail": "缓存到期后后台重算"})
    next_tasks.sort(key=lambda t: t["at"] or "")

    errors = {
        "total_24h": sum(g["n"] for g in err_groups),
        "groups": [{"source": g["source"], "count": g["n"],
                    "last_at": _iso(g["last_ts"])} for g in err_groups],
        "latest": [{"ts": _iso(e["ts"]), "source": e["source"],
                    "message": e["message"]} for e in err_latest],
    }
    return {"version": APP_VERSION, "now": _iso(now), "stats": stats,
            "boards": boards, "workers": workers,
            "next_tasks": next_tasks, "errors": errors,
            "files": _system_files()}



# ---------------------------------------------------------------- fund detail page (v1.5.0)
# Holder counts + in-library ranking, long NAV history, HS300 benchmark,
# industry distribution and the sector fund-flow board. Everything is
# cached in SQLite; a missing upstream value stays missing (never faked).

async def _fetch_holders_bg(code: str):
    try:
        await fetch_fund_holders(code)
    except Exception:
        pass


async def _fetch_holders_em(code: str) -> Optional[dict]:
    """Best-effort Eastmoney holder-count fallback: the fundf10 概况 page
    sometimes carries a 持有人户数 figure. Unverified across funds; None
    when the pattern is absent (fuyao stays the primary source)."""
    try:
        resp = await upstream_get(
            f"https://fundf10.eastmoney.com/jbgk_{code}.html",
            referer="https://fundf10.eastmoney.com/", timeout=15)
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", resp.text))
        m = re.search(r"持有人户数[^\d]{0,10}([\d,]+)\s*户", text)
        if m:
            return {"holder_count": int(m.group(1).replace(",", "")),
                    "report_date": None}
    except Exception:
        pass
    return None


async def fetch_fund_holders(code: str) -> Optional[dict]:
    """{"holder_count", "report_date"} for one fund, DB-cached 7 days.
    Primary: fuyao fund/holders/detail (merged share classes,
    holder_amount). Fallback: Eastmoney fundf10 概况 page parse.
    Never raises; None when no source yields a count."""
    with db() as conn:
        row = conn.execute(
            "SELECT holder_count, report_date, updated_at FROM fund_holders WHERE fund_code=?",
            (code,)).fetchone()
    if row and row["holder_count"] and time.time() - row["updated_at"] < HOLDER_TTL:
        return {"holder_count": row["holder_count"], "report_date": row["report_date"]}
    got = None
    if FUYAO_ENABLED:
        try:
            node = await _fuyao_get(
                f"/api/fund/holders/detail?thscode={code}.OF&merge_scope=merged")
            items = [it for it in (node.get("item") or []) if isinstance(it, dict)]
            merged = next((it for it in items if it.get("merge_scope") == "merged"), items[0] if items else None)
            if merged and merged.get("holder_amount"):
                got = {"holder_count": int(merged["holder_amount"]),
                       "report_date": _fuyao_date(merged.get("report_date_ms"))}
        except Exception:
            got = None
    if got is None:
        got = await _fetch_holders_em(code)
    if got is None:
        return {"holder_count": row["holder_count"], "report_date": row["report_date"]} if row and row["holder_count"] else None
    with db() as conn:
        conn.execute(
            "INSERT INTO fund_holders(fund_code, holder_count, report_date, updated_at) "
            "VALUES(?,?,?,?) ON CONFLICT(fund_code) DO UPDATE SET "
            "holder_count=excluded.holder_count, report_date=excluded.report_date, "
            "updated_at=excluded.updated_at",
            (code, got["holder_count"], got["report_date"], time.time()))
    return got


def _holder_library_codes() -> set:
    """Funds in the holder-ranking library: every distinct watchlist fund
    plus every fund currently shown on a ranking board (prewarm pool).
    The library only grows; as it grows the in-library rank approaches
    the real full-market rank."""
    codes = set()
    with db() as conn:
        codes.update(r[0] for r in conn.execute(
            "SELECT DISTINCT fund_code FROM user_funds").fetchall())
    try:
        codes |= _prewarm_pool_codes()
    except Exception:
        pass
    return codes


def _holder_rank(code: str) -> Optional[dict]:
    """{"rank", "total"} for a fund among library funds whose holder count
    is known (cached rows only — no upstream calls). None when unknown."""
    with db() as conn:
        rows = conn.execute(
            "SELECT fund_code, holder_count FROM fund_holders WHERE holder_count IS NOT NULL"
        ).fetchall()
    known = {r["fund_code"]: r["holder_count"] for r in rows}
    lib = _holder_library_codes()
    pool = {c: n for c, n in known.items() if c in lib}
    if code not in pool:
        return None
    rank = 1 + sum(1 for n in pool.values() if n > pool[code])
    return {"rank": rank, "total": len(pool)}


def _adjusted_nav_series(hist):
    """[(date, adj_nav)] oldest->newest, dividend-reinvested (复权).

    hist: [(date, nav, change_pct, div)] newest-first, div = per-share
    dividend paid that day (0 when none). adj(first)=nav(first);
    adj(t)=adj(t-1)*(nav(t)+div(t))/nav(t-1). A fund that never pays
    dividends gets adj==nav, so its chart is identical to before.
    Do NOT use 累计净值 LJJZ ratios instead: LJJZ mixes in dividends
    paid before the window (008163 LJJZ ratio gives +4.70%, the true
    reinvested 1y return is +8.02%).
    """
    rows = sorted(hist, key=lambda r: r[0])
    out = []
    prev_nav = None
    prev_adj = None
    for row_date, nav, _chg, div in rows:
        if prev_nav is None or not prev_nav:
            adj = float(nav)
        else:
            adj = prev_adj * (float(nav) + float(div or 0)) / prev_nav
        out.append((row_date, adj))
        prev_nav, prev_adj = float(nav), adj
    return out


async def fetch_nav_history_detail(code: str, days: int = 750) -> list:
    """[(date, nav, change_pct, div)] newest first, up to `days` NAV days,
    cached in fund_nav_history (24h). div = per-share dividend paid that
    day (eastmoney lsjz FHFCZ, 0 when none); it is what turns the DWJZ
    series into a dividend-reinvested (复权) series downstream. Primary:
    lsjz paging (20/page, 0.15s spacing so a 3y pull stays well under
    the fund-API limit). Partial pages are kept; on total failure, fuyao
    range=tyear (3y) / year. [] when no source yields history (never
    fabricated)."""
    with db() as conn:
        rows = conn.execute(
            "SELECT date, nav, change_pct, div, fetched_at FROM fund_nav_history "
            "WHERE fund_code=? ORDER BY date DESC", (code,)).fetchall()
    # Rows cached before the div column existed have div NULL: treat them
    # as stale (refetch) rather than as "no dividend".
    if (rows and time.time() - max(r["fetched_at"] for r in rows) < NAV_HISTORY_TTL
            and all(r["div"] is not None for r in rows)):
        return [(r["date"], r["nav"], r["change_pct"], r["div"]) for r in rows[:days]]
    out = []
    try:
        page, pages = 1, max(1, math.ceil(days / 20))
        while len(out) < days and page <= pages:
            resp = await upstream_get(
                f"https://api.fund.eastmoney.com/f10/lsjz?fundCode={code}"
                f"&pageIndex={page}&pageSize=20",
                referer=f"https://fund.eastmoney.com/f10/jjjz_{code}.html",
            )
            items = (resp.json().get("Data") or {}).get("LSJZList") or []
            if not items:
                break
            for it in items:
                try:
                    # FHFCZ: per-share dividend paid that day ("" when
                    # none); it is what turns the DWJZ series into a
                    # reinvested (复权) series downstream.
                    out.append((it["FSRQ"], float(it["DWJZ"]), float(it["JZZZL"] or 0),
                                float(it.get("FHFCZ") or 0)))
                except (TypeError, ValueError, KeyError):
                    continue
            page += 1
            if len(out) < days and page <= pages:
                await asyncio.sleep(0.15)
    except Exception:
        pass
    if not out and FUYAO_ENABLED:
        try:
            rng = "tyear" if days > 365 else "year"
            node = await _fuyao_get(
                f"/api/fund/performance/nav?thscode={code}.OF&range={rng}&nav_type=unit")
            items = [it for it in (node.get("item") or [])
                     if isinstance(it, dict) and it.get("unit_nav") is not None]
            items.sort(key=lambda it: it.get("nav_date") or 0)
            for i, it in enumerate(items):
                cur = float(it["unit_nav"])
                prev = float(items[i - 1]["unit_nav"]) if i else None
                chg = round((cur / prev - 1) * 100, 2) if prev else 0.0
                # fuyao nav payloads carry no dividend field: div 0 means
                # this path is treated as no-dividend (adjusted == DWJZ).
                out.append((_fuyao_date(it.get("nav_date")), cur, chg, 0.0))
            out = out[::-1]
        except Exception:
            out = []
    if out:
        now = time.time()
        with db() as conn:
            conn.executemany(
                "INSERT INTO fund_nav_history(fund_code, date, nav, change_pct, div, fetched_at) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(fund_code, date) DO UPDATE SET "
                "nav=excluded.nav, change_pct=excluded.change_pct, div=excluded.div, fetched_at=excluded.fetched_at",
                [(code, d, n, c, dv, now) for d, n, c, dv in out])
    return out[:days]


async def _estimate_one(code: str, fund_name: str = "") -> dict:
    """Single-fund live estimate, mirroring /api/estimates for one fund
    (same helpers, same β calibration, feeder/bond branches). Used by the
    detail page so it works even for funds outside the viewer's watchlist."""
    try:
        nav = await _singleflight(f"nav:{code}:", lambda: fetch_nav(code))
    except Exception:
        nav = {"nav_date": None, "dwjz": None, "jzzzl": None,
               "prev_nav_date": None, "prev_dwjz": None, "prev_jzzzl": None, "stale": True}
    try:
        hold = await _singleflight(f"hold:{code}", lambda: fetch_holdings(code))
    except Exception:
        hold = {"holdings": [], "report_label": None, "report_date": None, "stale": True}
    mmap = await _singleflight(f"mmap:{code}", lambda: fetch_stock_market_map(code))
    syms = [await holding_quote_symbol(h, mmap) for h in hold["holdings"]]
    try:
        stock_position = await _singleflight(
            f"spos:{code}", lambda: fetch_stock_position(code))
    except Exception:
        stock_position = None
    coverage = sum(h["weight"] for h in hold["holdings"])
    # Feeder: tracking-index symbol joins the batch quotes (same
    # quote-fresh source as the card / recorder / curve final point).
    feeder_idx = None
    quote_syms = [s for s in syms if s] + list(BOND_PROXY_SYMBOLS)
    if coverage == 0 and _is_feeder(fund_name, hold["holdings"]):
        feeder_idx = await resolve_fund_index(code)
        isym = _index_quote_symbol(
            feeder_idx.get("secid")) if feeder_idx else None
        if isym:
            quote_syms.append(isym)
    quotes = await fetch_quotes(quote_syms)
    q_stale = quotes_stale()
    # TrueNAV 1.3 residual half-blend, same top-3 theme weights as the
    # card/curve paths.
    with db() as conn:
        _main_themes = _stock_main_themes(
            conn, [h["code"] for h in hold["holdings"] if h["code"]])
    _theme_change = (await _theme_blend_changes(
        {code: _fund_theme_weights(hold["holdings"], _main_themes)[:3]})
    ).get(code)
    est_pct, _ = _live_est_pct(hold["holdings"], syms, quotes, stock_position,
                               theme_change=_theme_change)
    # Extended-hours estimate, same loop as /api/estimates (same US
    # ext-vs-regular choice, same residual fill, raw by design — no
    # beta calibration): feeds the detail page's 盘前/盘后行, which the
    # main estimate alone cannot show (in US pre/post it is still the
    # previous regular session's move).
    detail = []
    est_pct_ext = 0.0
    has_us = has_ext = False
    quoted_w_ext = wchg_ext = 0.0
    for h, sym in zip(hold["holdings"], syms):
        q = quotes.get(sym) if sym else None
        detail.append({**h, "change_pct": round(q["change_pct"], 2) if q else None,
                       "change_pct_ext": None})
        if q:
            chg_ext = q.get("change_pct_ext")
            detail[-1]["change_pct_ext"] = round(chg_ext, 2) if chg_ext is not None else None
            if sym and sym.startswith("gb_"):
                has_us = True
                if chg_ext is not None:
                    has_ext = True
                chg_used = chg_ext if chg_ext is not None else q["change_pct"]
            else:
                chg_used = q["change_pct"]
            est_pct_ext += h["weight"] * chg_used / 100
            quoted_w_ext += h["weight"]
            wchg_ext += h["weight"] * chg_used
    residual_ext = _residual_pct(coverage, stock_position)
    if residual_ext > 0 and quoted_w_ext > 0:
        est_pct_ext += residual_ext * (wchg_ext / quoted_w_ext) / 100
    ftype = await fetch_fund_type(code) or ""
    is_mrf = ftype == "香港互认基金" or code[:3] in ("968", "969")
    today_et = datetime.now(ET_TZ).date()
    us_holiday = _us_holiday_fund(datetime.now(ET_TZ), hold["holdings"])
    # CN pre-open (same predicate as the card/curve): no estimate — the
    # raw 0.00% plus beta alpha would invent a fake move before the open.
    cn_preopen = _preopen_no_us(datetime.now(CN_TZ), hold["holdings"])
    # CN non-trading day (weekend / holiday), no US holdings: the A/HK
    # quotes are Friday's replay — no estimate (see _cn_closed_no_us).
    cn_closed = _cn_closed_no_us(datetime.now(CN_TZ), hold["holdings"])
    feeder_applied = bond_applied = False
    if coverage == 0 and _is_feeder(fund_name, hold["holdings"]):
        idx = feeder_idx
        us_idx_holiday = (idx and idx.get("secid")
                          and idx["secid"].split(".", 1)[0] in ("105", "106", "107")
                          and today_et in US_HOLIDAYS)
        if idx and idx.get("secid") and not us_idx_holiday:
            isym = _index_quote_symbol(idx["secid"])
            iq = quotes.get(isym) if isym else None
            if iq and iq.get("change_pct") is not None:
                chg = iq["change_pct"]
            else:
                async with _trends_sem:
                    tr = await fetch_stock_trends(
                        idx["secid"],
                        datetime.now(CN_TZ).strftime("%Y-%m-%d"))
                chg = _index_latest_chg(tr)
            if chg is not None:
                feeder_applied, est_pct, coverage = True, chg, 100.0
    bond_row = None
    bond_proxy = BOND_PROXY_DEFAULT
    if not feeder_applied and _is_bond_proxy_ftype(ftype):
        _bname, _bbench, _bhold = _bond_context(code, fund_name)
        bond_row = _bond_beta_row(code)
        bond_got = _bond_proxy_estimate(
            _quoted_weight(hold["holdings"], syms, quotes), ftype,
            quotes, _bname, _bbench, bond_row,
            holdings=hold["holdings"] or _bhold)
        if bond_got is not None:
            bond_proxy = bond_got[0]
            bond_applied, est_pct = True, bond_got[1]
    if cn_preopen or us_holiday or cn_closed:
        est_pct = None
    # QDII overseas fallback (TrueNAV 1.2 QDII 适配): same quality gate
    # as /api/estimates — a thin/stale overseas disclosure degrades to
    # official-NAV-only instead of a partial-coverage estimate.
    degraded_reason = None
    if est_pct is not None and hold.get("source") == "overseas" \
            and not feeder_applied and not bond_applied:
        quoted_w = sum(h["weight"] for h, sym in zip(hold["holdings"], syms)
                       if sym and sym in quotes)
        ok, degraded_reason = _overseas_estimate_ok(
            coverage, quoted_w, hold.get("report_date"))
        if not ok:
            est_pct = None
    no_stock = coverage == 0 and not feeder_applied and not bond_applied
    warming = (no_stock and nav["dwjz"] is None and not is_mrf
               and "货币" not in ftype and not _is_bond_proxy_ftype(ftype))
    if no_stock:
        # No stock holdings and no feeder/bond fallback: there is no
        # estimate at all — None, not the 0.00% _live_est_pct returns
        # for an empty holding list (the list page shows null/— the
        # same way; the detail frontend keeps its no_stock_holdings
        # guard as a fallback).
        est_pct = None
    beta_row = _beta_row(code)
    _ensure_beta(code)
    beta_applied = False
    if est_pct is not None and not feeder_applied and not bond_applied and not no_stock and not is_mrf:
        cal = _apply_beta(est_pct, beta_row)
        if cal != est_pct:
            beta_applied, est_pct = True, cal
    # Ext estimate only when the fund holds US stocks with valid ext data
    # (change_pct_ext is None during US regular hours -> null then too).
    show_ext = has_us and has_ext and degraded_reason is None
    is_qdii = "QDII" in ftype or "QDII" in (fund_name or "")
    est_nav, est_nav_ext = _anchored_est_navs(
        nav, est_pct, est_pct_ext, show_ext,
        is_qdii=is_qdii, is_mrf=is_mrf, holdings=hold["holdings"],
        us_holiday=us_holiday, cn_closed=cn_closed)
    return {"est_change_pct": round(est_pct, 2) if est_pct is not None else None,
            "est_nav": round(est_nav, 4) if est_nav else None,
            "est_change_pct_ext": round(est_pct_ext, 2) if show_ext else None,
            "est_nav_ext": round(est_nav_ext, 4) if est_nav_ext else None,
            "nav_date": nav["nav_date"], "dwjz": nav["dwjz"], "jzzzl": nav["jzzzl"],
            "prev_nav_date": nav.get("prev_nav_date"), "prev_dwjz": nav.get("prev_dwjz"),
            "prev_jzzzl": nav.get("prev_jzzzl"),
            "coverage_pct": round(coverage, 2),
            "fund_type": ftype, "is_mrf": is_mrf,
            "bond_est": bond_applied, "no_stock_holdings": no_stock and not warming,
            "warming": warming, "holdings": detail,
            "bond_proxy_name": bond_proxy[2] if bond_applied else None,
            "credibility": (_bond_credibility(bond_row) if bond_applied
                            else _credibility(beta_row) if not (
                                feeder_applied or no_stock or is_mrf)
                            else None),
            "beta": (round(bond_row["beta"], 3) if (
                        bond_applied and est_pct is not None
                        and _bond_beta_matches(bond_row, bond_proxy[1][2:]))
                     else round(beta_row["beta"], 3) if (
                        beta_applied and beta_row
                        and beta_row.get("beta") is not None) else None),
            "us_holiday": us_holiday,
            "cn_preopen": cn_preopen,
            "cn_closed": cn_closed,
            "report_label": hold["report_label"], "report_date": hold["report_date"],
            "holdings_source": hold.get("source"),
            "degraded_reason": degraded_reason,
            "stale": False if no_stock else (nav.get("stale") or hold.get("stale") or q_stale)}


_FTYPE_CAT = (("股票", "gp"), ("混合", "hh"), ("债券", "zq"),
              ("指数", "zs"), ("QDII", "qdii"), ("FOF", "fof"))


def _nav_history_cached(code: str, days: int):
    """Fresh cached NAV history or None (never fetches upstream)."""
    with db() as conn:
        rows = conn.execute(
            "SELECT date, nav, change_pct, div, fetched_at FROM fund_nav_history "
            "WHERE fund_code=? ORDER BY date DESC", (code,)).fetchall()
    # Rows cached before the div column existed have div NULL: treat them
    # as stale (refetch) rather than as "no dividend".
    if (rows and time.time() - max(r["fetched_at"] for r in rows) < NAV_HISTORY_TTL
            and all(r["div"] is not None for r in rows)):
        return [(r["date"], r["nav"], r["change_pct"], r["div"]) for r in rows[:days]]
    return None


@app.get("/api/fund/{code}")
async def fund_detail(code: str, session: Optional[str] = Cookie(default=None)):
    """Single-fund detail page data (v1.5.0): live estimate, 1y return and
    NAV history (up to 3y, cached), HS300 benchmark curve, tracking-index
    info, same-category fund count, industry distribution, holder count
    + in-library rank. Sections that fail upstream return null/empty —
    the frontend shows a loading/empty state, never invented numbers."""
    current_user_id(session)
    if not FUND_CODE_RE.fullmatch(code):
        raise HTTPException(400, "基金代码需为 6 位数字")
    name = None
    with db() as conn:
        row = conn.execute(
            "SELECT fund_name FROM user_funds WHERE fund_code=? ORDER BY id LIMIT 1",
            (code,)).fetchone()
    if row and row["fund_name"] and row["fund_name"] != code:
        name = row["fund_name"]
    if not name:
        try:
            resp = await upstream_get(
                f"https://fundsuggest.eastmoney.com/FundSearch/api/FundSearchAPI.ashx?m=1&key={code}")
            name = next((d["NAME"] for d in resp.json().get("Datas", [])
                         if d.get("CODE") == code and _is_fund_entry(d)), None)
        except Exception:
            name = None
    name = name or code
    est = await _singleflight(f"one:{code}", lambda: _estimate_one(code, name))
    # NAV history + 1y return on the adjusted (复权) series (latest
    # adjusted NAV vs the trading day ~365d ago).
    # Cache-first: a cold fund's 3y pull takes 60-80s upstream, so the
    # detail page must NOT block on it — return what is cached now,
    # start the fetch in the background, and tell the frontend to poll
    # (warming=true) instead of opening on an empty page.
    hist = _nav_history_cached(code, 750)
    warming = False
    if hist is None:
        warming = True
        hist = []
        asyncio.create_task(fetch_nav_history_detail(code, 750))
    # 1y return on the dividend-reinvested (复权) series: the DWJZ ratio
    # understates dividend payers (008163: -0.50% vs the true +8.02%).
    adj_map = dict(_adjusted_nav_series(hist)) if hist else {}
    y1 = None
    if len(hist) >= 2:
        try:
            latest_d = datetime.strptime(hist[0][0], "%Y-%m-%d").date()
            target = latest_d - timedelta(days=365)
            old = next((h for h in hist
                        if datetime.strptime(h[0], "%Y-%m-%d").date() <= target), None)
            if old and adj_map.get(old[0]):
                y1 = round((adj_map[hist[0][0]] / adj_map[old[0]] - 1) * 100, 2)
        except Exception:
            y1 = None
    # HS300 benchmark: cumulative return aligned to the NAV dates
    hs300 = []
    try:
        closes = await fetch_daily_closes(HS300_SECID, days=1100)
        dates = sorted(closes)
        if dates:
            base = closes[dates[0]]
            by_date = {}
            for d in dates:
                by_date[d] = closes[d]
            for hdate, _nav, _chg, _div in reversed(hist):  # oldest -> newest
                c = by_date.get(hdate)
                if c is None:
                    earlier = [d for d in dates if d <= hdate]
                    c = closes[earlier[-1]] if earlier else None
                if c and base:
                    hs300.append({"date": hdate,
                                  "ret": round((c / base - 1) * 100, 2)})
    except Exception:
        hs300 = []
    # Tracking index (feeder funds) + today's index change
    index_info = None
    try:
        idx = await resolve_fund_index(code)
        if idx:
            index_info = {"name": idx["index_name"], "secid": idx["secid"],
                          "change_pct": None}
            closes = await fetch_daily_closes(idx["secid"]) if idx.get("secid") else {}
            ds = sorted(closes)
            if len(ds) >= 2 and closes[ds[-2]]:
                index_info["change_pct"] = round(
                    (closes[ds[-1]] / closes[ds[-2]] - 1) * 100, 2)
    except Exception:
        index_info = None
    # Same-category fund count from the cached returns board (if warmed)
    same_cat_count = None
    try:
        ftype = est["fund_type"] or ""
        cat = next((c for k, c in _FTYPE_CAT if k in ftype), None)
        if cat:
            payload, _fetched = await asyncio.to_thread(rank_cache_get, f"returns_{cat}")
            if payload:
                same_cat_count = len(payload.get("rows") or [])
    except Exception:
        same_cat_count = None
    # Industry distribution: holdings grouped by industry (absolute % of
    # NAV), with the same live quotes feeding each industry's change.
    industries = []
    try:
        hold = await fetch_holdings(code)
        holdings = hold["holdings"]
        if holdings:
            mmap = await fetch_stock_market_map(code)
            syms = [await holding_quote_symbol(h, mmap) for h in holdings]
            quotes = await fetch_quotes([s for s in syms if s])
            inds = {}
            for h, sym in zip(holdings, syms):
                ind = await fetch_industry(h["code"])
                if not ind or not h["weight"]:
                    continue
                a = inds.setdefault(ind, {"w": 0.0, "num": 0.0, "den": 0.0})
                a["w"] += h["weight"]
                q = quotes.get(sym) if sym else None
                if q:
                    a["num"] += h["weight"] * q["change_pct"]
                    a["den"] += h["weight"]
            industries = sorted(
                ({"name": _short_industry(k),
                  "share_pct": round(v["w"], 1),
                  "change_pct": round(v["num"] / v["den"], 2) if v["den"] else None}
                 for k, v in inds.items()),
                key=lambda x: -x["share_pct"])
        if not industries and FUYAO_ENABLED:
            sec = await fetch_industry_allocation_fuyao(code)
            if sec:
                industries = [{"name": sec["name"], "share_pct": sec["share_pct"],
                               "change_pct": sec.get("change_pct")}]
    except Exception:
        industries = []
    holders = await fetch_fund_holders(code)
    rank = _holder_rank(code) if holders else None
    return {
        "fund_code": code, "fund_name": name,
        "fund_type": est["fund_type"], "is_qdii": bool("QDII" in (est["fund_type"] or "")),
        "is_mrf": est["is_mrf"], "bond_est": est["bond_est"],
        "no_stock_holdings": est["no_stock_holdings"],
        "est_warming": est.get("warming", False),
        "holdings": est.get("holdings") or [],
        "est_change_pct": est["est_change_pct"], "est_nav": est["est_nav"],
        "est_change_pct_ext": est["est_change_pct_ext"], "est_nav_ext": est["est_nav_ext"],
        "nav_date": est["nav_date"], "dwjz": est["dwjz"], "jzzzl": est["jzzzl"],
        "prev_nav_date": est["prev_nav_date"], "prev_dwjz": est["prev_dwjz"],
        "prev_jzzzl": est["prev_jzzzl"],
        "coverage_pct": est["coverage_pct"],
        "stale": est.get("stale", False),
        "report_label": est["report_label"], "report_date": est["report_date"],
        "y1_return": y1,
        "warming": warming,
        "nav_history": [{"date": d, "nav": n, "change": c,
                         "adj_nav": round(adj_map[d], 4)} for d, n, c, _dv in hist],
        "hs300": hs300,
        "index": index_info, "same_cat_count": same_cat_count,
        "industries": industries,
        "holders": ({"count": holders["holder_count"],
                     "report_date": holders["report_date"],
                     "rank": rank["rank"] if rank else None,
                     "total": rank["total"] if rank else None}
                    if holders else None),
    }


# 板块资金流双源（2026-12-21，Tristan 批准接入腾讯）：东财 push2 为主源，
# 静默/失败时腾讯 proxy.finance.qq.com getRank 兜底。两口径板块划分与
# 主力定义都不同（东财行业/超大单+大单分档 vs 腾讯申万行业/单笔
# ≥20万元或≥6万股），数值不可混比：payload 带 source/source_label/
# caliber，整榜原子替换、从不把两源行拼进同一榜，页面按标签标注切换。
# 腾讯 sort_type 不支持按 zljlr 排序（2026-12-21 实测 sort_type error），
# 故分页取全（行业 31 个 1 页、概念约 811 个 5 页/200条）后本地按
# 主力净流入排序取前 50；60s 缓存 + 注册表预算（tx_sector_flow
# 12/分钟、并发 2、腾讯榜单组 30/分钟）克制刷新。个股榜同理：
# getBoardRankList 全市场约 5580 只 28 页/200条，300s 缓存。
_SECTOR_FLOW_KINDS = {
    "industry": {"em_fs": "m:90+t:2", "tx_board": "hy",
                 "em_label": "东方财富·东财行业", "tx_label": "腾讯·申万"},
    "concept": {"em_fs": "m:90+t:3", "tx_board": "gn",
                "em_label": "东方财富·东财概念", "tx_label": "腾讯·概念板块"},
}
_EM_FLOW_CALIBER = "主力=超大单+大单净流入（东财分档）"
_TX_FLOW_CALIBER = "主力=单笔≥20万元或≥6万股（腾讯口径，与东财数值不可直接比较）"
_TX_RANK_PAGE = 200          # 腾讯榜单单页上限（实测 count=1000 参数错误）
_TX_SECTOR_MAX_PAGES = 8     # 概念约 811 个=5 页；超限不拿截断榜冒充全榜
_TX_STOCK_MAX_PAGES = 32     # 全市场约 5580 只=28 页


def _wan_to_yi(v):
    """腾讯榜单金额单位为万元 -> 亿元（2 位）；缺失/非数返回 None。"""
    n = _fnum(v)
    return round(n / 10000, 2) if n is not None else None


def _parse_em_sector_rows(diff) -> list:
    items = []
    for d in diff or []:
        # clist fields: f12 = 板块代码, f14 = 板块名称, f3 = 涨跌幅%,
        # f62 = 主力净流入(元), f184/f66 = 超大单/大单净流入(元，旧口径保留)。
        if not isinstance(d, dict) or d.get("f14") is None:
            continue
        items.append({
            "code": d.get("f12"),
            "name": d["f14"],
            "change_pct": _fnum(d.get("f3")),
            "main_net": round((d.get("f62") or 0) / 1e8, 2),
            "super_net": round((d.get("f184") or 0) / 1e8, 2),
            "big_net": round((d.get("f66") or 0) / 1e8, 2),
            "main_net_5d": None, "main_net_20d": None,
            "up_count": None, "total_count": None,
            "leader_name": None, "leader_change_pct": None,
        })
    return items


def _parse_tx_sector_rows(rows) -> list:
    """腾讯 getRank 行 -> 与东财同形 items（金额万元->亿元）。按 code
    去重：分页期间实时排序变动可能让同一板块跨页重复出现。"""
    items, seen = [], set()
    for d in rows or []:
        if not isinstance(d, dict) or not d.get("name"):
            continue
        code = d.get("code")
        if code in seen:
            continue
        seen.add(code)
        up = total = None
        m = re.fullmatch(r"(\d+)/(\d+)", str(d.get("zgb") or ""))
        if m:
            up, total = int(m.group(1)), int(m.group(2))
        leader = d.get("lzg") if isinstance(d.get("lzg"), dict) else {}
        items.append({
            "code": code,
            "name": d["name"],
            "change_pct": _fnum(d.get("zdf")),
            "main_net": _wan_to_yi(d.get("zljlr")),
            "super_net": None, "big_net": None,
            "main_net_5d": _wan_to_yi(d.get("zljlr_d5")),
            "main_net_20d": _wan_to_yi(d.get("zljlr_d20")),
            "up_count": up, "total_count": total,
            "leader_name": leader.get("name"),
            "leader_change_pct": _fnum(leader.get("zdf")),
        })
    return [x for x in items if x["main_net"] is not None]


def _parse_tx_stock_rows(rows) -> list:
    """腾讯 getBoardRankList 行 -> 个股 items（金额万元->亿元）。
    5 日主力净流入无现成字段，用 zllr_d5-zllc_d5（主力流入-流出）算。"""
    items, seen = [], set()
    for d in rows or []:
        if not isinstance(d, dict) or not d.get("name") or not d.get("code"):
            continue
        code = re.sub(r"^(sh|sz|bj)", "", str(d["code"]), flags=re.I)
        if code in seen:
            continue
        seen.add(code)
        in5, out5 = _fnum(d.get("zllr_d5")), _fnum(d.get("zllc_d5"))
        items.append({
            "code": code,
            "name": d["name"],
            "change_pct": _fnum(d.get("zdf")),
            "price": _fnum(d.get("zxj")),
            "main_net": _wan_to_yi(d.get("zljlr")),
            "main_net_5d": (round((in5 - out5) / 10000, 2)
                            if in5 is not None and out5 is not None else None),
            "turnover_yi": _wan_to_yi(d.get("turnover")),
        })
    return [x for x in items if x["main_net"] is not None]


async def _tx_rank_rows(url_for_offset, max_pages: int) -> tuple:
    """分页取全腾讯榜单，返回 (total, rows)。所有请求经 upstream_get
    统一放行记账；分批 4 页并发（注册表并发上限 2 实际限流），避免
    一次 gather 28 页时后排请求等放行超过预算等待上限被抑制。"""
    async def one(offset):
        resp = await upstream_get(url_for_offset(offset),
                                  referer="https://gu.qq.com/", timeout=10)
        data = resp.json()
        if not isinstance(data, dict) or data.get("code") != 0:
            raise ValueError(f"tencent rank code={(data or {}).get('code')}")
        node = data.get("data") or {}
        rows = node.get("rank_list")
        if not isinstance(rows, list) or not rows:
            raise ValueError("empty tencent rank page")
        total = _fnum(node.get("total"))
        return (int(total) if total is not None else None), rows

    total, rows = await one(0)
    if total is None:
        total = len(rows)
    offsets = list(range(_TX_RANK_PAGE, total, _TX_RANK_PAGE))
    if len(offsets) + 1 > max_pages:
        raise ValueError(
            f"tencent rank total {total} exceeds {max_pages} pages")
    for i in range(0, len(offsets), 4):
        batch = await asyncio.gather(*(one(o) for o in offsets[i:i + 4]))
        for _t, page_rows in batch:
            rows.extend(page_rows)
    return total, rows


async def _compute_sector_flow_em(kind: str) -> dict:
    """东财 push2 clist 行业/概念板块（m:90 t:2/t:3）按主力净流入
    (f62) 前 50。静默期 upstream_get 直接抛 UpstreamSuppressed，
    不发请求、不重试，调用方切腾讯。"""
    cfg = _SECTOR_FLOW_KINDS[kind]
    resp = await upstream_get(
        "https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=50&po=1&np=1"
        "&ut=bd1d9ddb04089700cf9c27f6f742628&fltt=2&invt=2&fid=f62&fs="
        + cfg["em_fs"] + "&fields=f12,f14,f3,f62,f184,f66,f69,f72",
        referer="https://quote.eastmoney.com/", timeout=15)
    diff = ((resp.json().get("data") or {}).get("diff")) or []
    items = _parse_em_sector_rows(diff)
    if not items:
        raise ValueError("empty sector flow")
    return {"items": items, "updated_at": now_iso(), "kind": kind,
            "source": "eastmoney", "source_label": cfg["em_label"],
            "caliber": _EM_FLOW_CALIBER, "fallback": False,
            "total_boards": None}


async def _compute_sector_flow_tx(kind: str) -> dict:
    cfg = _SECTOR_FLOW_KINDS[kind]
    total, rows = await _tx_rank_rows(
        lambda offset: (
            "https://proxy.finance.qq.com/cgi/cgi-bin/rank/pt/getRank"
            f"?board_type={cfg['tx_board']}&sort_type=priceRatio"
            f"&direct=down&offset={offset}&count={_TX_RANK_PAGE}"),
        _TX_SECTOR_MAX_PAGES)
    items = sorted(_parse_tx_sector_rows(rows),
                   key=lambda x: x["main_net"], reverse=True)[:50]
    if not items:
        raise ValueError("empty tencent sector flow")
    return {"items": items, "updated_at": now_iso(), "kind": kind,
            "source": "tencent", "source_label": cfg["tx_label"],
            "caliber": _TX_FLOW_CALIBER, "fallback": True,
            "total_boards": total}


async def _compute_sector_flow(kind: str = "industry") -> dict:
    """Sector fund-flow board (v1.5.0 东财单源；2026-12-21 加腾讯兜底):
    东财优先，静默/失败切腾讯申万/概念口径并在 payload 标注来源；
    两源都失败则抛错，_board_payload 继续 serving 上一份已标注来源的
    缓存（不空白、不拼口径）。fuyao capital-flow is AI-client-only
    (code 2004) and is deliberately NOT used."""
    if kind not in _SECTOR_FLOW_KINDS:
        kind = "industry"
    try:
        return await _compute_sector_flow_em(kind)
    except Exception as em_err:
        try:
            return await _compute_sector_flow_tx(kind)
        except Exception as tx_err:
            raise RuntimeError(
                f"sector flow unavailable: em={em_err!r} tx={tx_err!r}"
            ) from tx_err


async def _compute_stock_flow() -> dict:
    """个股主力净流入榜（2026-12-21 腾讯 getBoardRankList 全市场快照）：
    sort_type 不支持 zljlr，分页取全约 5580 只本地排序前 50，
    300s 缓存 + tx_stock_flow 预算 30/分钟、并发 2。"""
    total, rows = await _tx_rank_rows(
        lambda offset: (
            "https://proxy.finance.qq.com/cgi/cgi-bin/rank/hs/"
            "getBoardRankList?_appver=11.17.0&board_code=aStock"
            f"&sort_type=turnover&direct=down&offset={offset}"
            f"&count={_TX_RANK_PAGE}"),
        _TX_STOCK_MAX_PAGES)
    items = sorted(_parse_tx_stock_rows(rows),
                   key=lambda x: x["main_net"], reverse=True)[:50]
    if not items:
        raise ValueError("empty tencent stock flow")
    return {"items": items, "updated_at": now_iso(), "kind": "stock",
            "source": "tencent", "source_label": "腾讯·个股",
            "caliber": _TX_FLOW_CALIBER, "fallback": False,
            "total_boards": total}


# ------------------------------------------------- 细主题板块（2026-12-16）
# 精选主题表（约 38 个）+ 股票→主题映射三路拼（新浪成分 / 同花顺 F10
# 逐股概念 / 人工钉选，另以证监会行业补银行证券等行业类主题）+ 基金
# 前十大持仓主主题权重归属 + 板块总览。指数走同花顺 bk 线
# （d.10jqka.com.cn/v6/line/bk_{码}/01/today.js 实时 + last.js 日线）。
# 每个 bk 码均经方案文档或 2026-12-16 实测 today.js 名称核对；拿不准
# 的主题不收。锂矿/CXO 无同名同花顺指数：成分用新浪节点补映射，指数
# 用替代口径并在 index_note 标注（锂矿=能源金属行业 bk_881267，
# CXO=CRO概念 bk_885927）。方案见 sector-overview-plan-20261216.md。
SECTOR_THEME_SEED = [
    # id, name, bk_code（指数）, kind, aliases（F10 clid，含 bk 本身）,
    # sina_node, csrc_names（证监会行业名）, index_note
    ("pcb", "PCB", "885959", "concept", ["885959"], None, [], "PCB概念指数"),
    ("cpo", "CPO", "886033", "concept", ["886033"], None, [], "共封装光学(CPO)指数"),
    ("passive", "被动元件", "886112", "concept", ["886112"], None, [], "MLCC概念指数（被动元件替代口径）"),
    ("semi", "半导体", "881121", "industry", ["885756"], None, [], "半导体行业指数；映射取F10芯片概念"),
    ("advanced_pkg", "先进封装", "886009", "concept", ["886009"], None, [], "先进封装指数"),
    ("ai_compute", "AI算力", "885957", "concept", ["885957"], None, [], "东数西算(算力)指数"),
    ("ai_app", "AI应用", "886108", "concept", ["886108"], None, [], "AI应用指数"),
    ("datacenter", "数据中心", "885887", "concept", ["885887"], None, [], "数据中心(AIDC)指数"),
    ("telecom", "通信设备", "881129", "industry", ["885556"], None,
     ["电信、广播电视和卫星传输服务"], "通信设备行业指数；映射取F10 5G概念"),
    ("robot", "机器人", "885517", "concept", ["885517"], None, [], "机器人概念指数"),
    ("military", "军工", "885700", "concept", ["885700"], None, [], "军工指数"),
    ("nev", "新能源汽车", "885431", "concept", ["885431"], None, [], "新能源汽车指数"),
    ("auto_parts", "汽车零部件", "881126", "industry", [], None,
     ["汽车制造业"], "汽车零部件行业指数"),
    ("battery", "电池", "881281", "industry", ["885710"], None, [],
     "电池行业指数；映射取F10锂电池概念"),
    ("solid_battery", "固态电池", "886032", "concept", ["886032"], None, [], "固态电池指数"),
    ("storage", "储能", "885921", "concept", ["885921"], None, [], "储能指数"),
    ("pv", "光伏", "881279", "industry", ["885531"], None, [],
     "光伏设备行业指数；映射取F10光伏概念"),
    ("lithium_mine", "锂矿", "881267", "industry", ["885922"], "gn_lk", [],
     "能源金属行业指数（锂矿替代口径）；成分新浪锂矿节点+F10盐湖提锂"),
    ("innovative_drug", "创新药", "886015", "concept", ["886015"], None, [], "创新药指数"),
    ("cxo", "CXO", "885927", "concept", ["885927"], "gn_CXOgn", [],
     "CRO概念指数（CXO替代口径）；成分新浪CXO节点+F10 CRO概念"),
    ("medical_device", "医疗器械", "881144", "industry", ["885539"], None, [],
     "医疗器械行业指数；映射取F10医疗器械概念"),
    ("chem_drug", "化学制药", "881140", "industry", [], None,
     ["医药制造业"], "化学制药行业指数"),
    ("baijiu", "白酒", "881273", "industry", ["885525"], None, [],
     "白酒行业指数；映射取F10白酒概念"),
    ("food", "食品加工", "881134", "industry", [], None,
     ["食品制造业", "农副食品加工业"], "食品加工制造行业指数"),
    ("appliance", "家电", "881131", "industry", ["885543"], None, [],
     "白色家电行业指数；映射取F10家用电器概念"),
    ("bank", "银行", "881155", "industry", [], None, ["货币金融服务"], "银行行业指数"),
    ("broker", "证券", "881157", "industry", [], None, ["资本市场服务"], "证券行业指数"),
    ("insurance", "保险", "881156", "industry", [], None, ["保险业"], "保险行业指数"),
    ("realestate", "房地产", "881153", "industry", [], None, ["房地产业"], "房地产行业指数"),
    ("construction", "建筑装饰", "881116", "industry", [], None,
     ["土木工程建筑业"], "建筑装饰行业指数"),
    ("coal", "煤炭", "881105", "industry", ["885914"], None,
     ["煤炭开采和洗选业"], "煤炭开采加工行业指数；映射取F10煤炭概念"),
    ("power", "电力", "881145", "industry", ["885936"], None,
     ["电力、热力生产和供应业"], "电力行业指数；映射取F10绿色电力概念"),
    ("grid", "电网设备", "881278", "industry", [], None, [], "电网设备行业指数"),
    ("precious", "贵金属", "881169", "industry", [], None, [], "贵金属行业指数"),
    ("industrial_metal", "工业金属", "881168", "industry", [], None,
     ["有色金属冶炼和压延加工业"], "工业金属行业指数"),
    ("rare_earth", "稀土永磁", "885343", "concept", ["885343"], None, [], "稀土永磁指数"),
    ("chemical", "化工", "881109", "industry", [], None,
     ["化学原料和化学制品制造业"], "化学制品行业指数（化工替代口径）"),
    ("hog", "猪肉", "885573", "concept", ["885573"], None, [], "猪肉指数"),
    ("agriculture", "农业种植", "885812", "concept", ["885812"], None, [], "农业种植指数"),
]
_SECTOR_THEME_BY_ID = {t[0]: t for t in SECTOR_THEME_SEED}
_SECTOR_ALIAS_TO_THEME = {}
for _t in SECTOR_THEME_SEED:
    for _clid in _t[4]:
        _SECTOR_ALIAS_TO_THEME[_clid] = _t[0]
_SECTOR_CSRC_TO_THEME = {}
for _t in SECTOR_THEME_SEED:
    for _ind in _t[6]:
        _SECTOR_CSRC_TO_THEME[_ind] = _t[0]
# 人工修正表（优先级最高）：F10 首位概念与主业不符的已知误归，人工
# 钉主主题。024481 验证口径（方案文档）：三环集团主业 MLCC/被动元件，
# F10 首位 CPO 不计；南亚新材（覆铜板）/德福科技（铜箔）/大族数控
# （PCB 设备）F10 首位分别为 CPO/CPO/先进封装，按主业钉 PCB。
SECTOR_MANUAL_PINS = {
    "300408": "passive",   # 三环集团：MLCC/陶瓷插芯，不计 CPO
    "688519": "pcb",       # 南亚新材：覆铜板
    "301511": "pcb",       # 德福科技：电解铜箔
    "301200": "pcb",       # 大族数控：PCB 钻孔设备
}
# 主主题来源优先级：人工钉选 > 新浪成分（锂矿/CXO 专属）> F10 概念
# rank > 证监会行业。同一股票只计一个主主题，防多概念重复计数。
_SECTOR_SOURCE_PRIORITY = {"manual": 0, "sina": 1, "ths_f10": 2, "industry": 3}
_SECTOR_DISPLAY_MIN_TOP = 5.0    # 第一主题占比低于此值回退粗行业
_SECTOR_DISPLAY_MIN_SECOND = 5.0  # 第二主题达到此值才双显
_SECTOR_F10_TTL = 30 * 86400     # F10 映射缓存 30 天刷新
_SECTOR_F10_FAIL_TTL = 86400     # F10 真失败 1 天后重试
_SECTOR_F10_RETRY_TTL = 3600     # F10 限流/瞬时失败 1 小时后重试（不记 fail）
# 一次性存量清理截止（2026-12-17 00:00 CST）：此前记的 fail 多为同花顺
# 软限流（200 空概念/熔断）整批误记 + 非股票代码必然无概念，启动时
# 幂等删除重置为待抓；截止后新记的真 fail 不受影响。
_SECTOR_F10_FAIL_CLEANUP_BEFORE = datetime(
    2026, 12, 17, tzinfo=CN_TZ).timestamp()
_SECTOR_SINA_TTL = 6 * 3600      # 新浪成分 6 小时刷新
_bk_today_cache: dict = {}   # bk -> (fetched_at, {date, current, name} | None)
_bk_last_cache: dict = {}    # bk -> (cn_date_str, [(date, close), ...])
_sector_sina_synced_at = 0.0
_sector_fund_theme_recomputed_at = 0.0


_A_SHARE_STOCK_PREFIXES = {
    "600", "601", "603", "605", "688", "689",   # 沪市主板/科创板
    "000", "001", "002", "003", "300", "301",   # 深市主板/创业板
    "920",                                       # 北交所新代码
}
_A_SHARE_BJ_PREFIXES = {"43", "83", "87", "88"}  # 北交所旧代码


def _is_a_share_stock_code(code) -> bool:
    """True only for A-share stock codes. ETF/LOF (51/56/58/15/16)、
    债券/可转债 (11/12 等)、B股 (200/900)、REITs (508/180) 等持仓
    代码在同花顺 F10 没有概念页，永不抓取、不记 fail。"""
    if not isinstance(code, str) or not re.fullmatch(r"\d{6}", code):
        return False
    return (code[:3] in _A_SHARE_STOCK_PREFIXES
            or code[:2] in _A_SHARE_BJ_PREFIXES)


def _ensure_sector_tables(conn):
    """细主题四表 + F10 回填标记表（同一 SQLite，启动幂等同步种子）。
    stock_theme 主键含 source：同一股票同一主题可同时有新浪/F10 两行，
    主主题按来源优先级取；stock_theme_fetch 记录逐股 F10 抓取状态，
    无精选概念的股票也不会被反复抓。"""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS sector_theme("
        "id TEXT PRIMARY KEY, name TEXT NOT NULL, bk_code TEXT NOT NULL, "
        "kind TEXT NOT NULL, sort_weight INTEGER NOT NULL DEFAULT 0, "
        "enabled INTEGER NOT NULL DEFAULT 1, alias_codes TEXT, "
        "sina_node TEXT, csrc_names TEXT, index_note TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS stock_theme("
        "code TEXT NOT NULL, theme_id TEXT NOT NULL, rank INTEGER NOT NULL, "
        "source TEXT NOT NULL, fetched_at REAL NOT NULL, "
        "PRIMARY KEY(code, theme_id, source))")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_stock_theme_code ON stock_theme(code)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS fund_theme("
        "fund_code TEXT NOT NULL, theme_id TEXT NOT NULL, "
        "weight_pct REAL NOT NULL, rank INTEGER NOT NULL, "
        "updated_at REAL NOT NULL, PRIMARY KEY(fund_code, theme_id))")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS user_sector_watch("
        "user_id INTEGER NOT NULL, theme_id TEXT NOT NULL, "
        "created_at TEXT NOT NULL, PRIMARY KEY(user_id, theme_id))")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS stock_theme_fetch("
        "code TEXT PRIMARY KEY, fetched_at REAL NOT NULL, status TEXT NOT NULL)")
    # 存量清理（幂等，每次启动执行）：非股票代码的 fail 永不该抓；
    # 截止前的 fail 是限流整批误记，重置待抓。截止后的真 fail 与
    # ok/retry 记录不动（口径见 _SECTOR_F10_FAIL_CLEANUP_BEFORE）。
    conn.execute(
        "DELETE FROM stock_theme_fetch WHERE status='fail' "
        "AND fetched_at < ?", (_SECTOR_F10_FAIL_CLEANUP_BEFORE,))
    non_stock = [(r[0],) for r in conn.execute(
        "SELECT code FROM stock_theme_fetch WHERE status='fail'")
        if not _is_a_share_stock_code(r[0])]
    if non_stock:
        conn.executemany(
            "DELETE FROM stock_theme_fetch WHERE code=?", non_stock)
    for i, (tid, name, bk, kind, aliases, sina_node, csrc, note) in \
            enumerate(SECTOR_THEME_SEED):
        conn.execute(
            "INSERT INTO sector_theme(id, name, bk_code, kind, sort_weight, "
            "enabled, alias_codes, sina_node, csrc_names, index_note) "
            "VALUES(?,?,?,?,?,1,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET name=excluded.name, "
            "bk_code=excluded.bk_code, kind=excluded.kind, "
            "sort_weight=excluded.sort_weight, enabled=1, "
            "alias_codes=excluded.alias_codes, sina_node=excluded.sina_node, "
            "csrc_names=excluded.csrc_names, index_note=excluded.index_note",
            (tid, name, bk, kind, i * 10, json.dumps(aliases), sina_node,
             json.dumps(csrc, ensure_ascii=False), note))
    seed_ids = [t[0] for t in SECTOR_THEME_SEED]
    marks = ",".join("?" * len(seed_ids))
    conn.execute(
        f"UPDATE sector_theme SET enabled=0 WHERE id NOT IN ({marks})",
        seed_ids)
    # 人工钉选以代码种子为准：先清旧 manual 行再重写，改种子即生效。
    conn.execute("DELETE FROM stock_theme WHERE source='manual'")
    now = time.time()
    for code, tid in SECTOR_MANUAL_PINS.items():
        conn.execute(
            "INSERT OR REPLACE INTO stock_theme"
            "(code, theme_id, rank, source, fetched_at) VALUES(?,?,0,'manual',?)",
            (code, tid, now))


def _parse_ths_f10_concepts(text: str) -> list:
    """同花顺 F10 concept.html -> [(clid, name, rank)]，rank 从 1 起按
    页面顺序（F10 排序）。clid 即 bk 码（实测三环集团首行
    clid=886033 共封装光学(CPO)）。"""
    out = []
    for m in re.finditer(r'clid="(\d+)">\s*([^<]+)', text or ""):
        out.append((m.group(1), m.group(2).strip(), len(out) + 1))
    return out


def _parse_sina_sector_codes(text: str) -> list:
    """新浪节点成分 json_v2 -> [6 位代码]。非 JSON/非列表返回 []。"""
    try:
        data = json.loads(text)
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    return [str(x.get("code")) for x in data
            if isinstance(x, dict) and re.fullmatch(r"\d{6}", str(x.get("code") or ""))]


def _parse_bk_jsonp(text: str):
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


def _parse_bk_today(text: str, bk: str):
    """today.js -> {date: YYYYMMDD, current: float, name} 或 None。
    字段实测：1=日期，7=开，8=高，9=低，11=现价，name=板块名。"""
    data = _parse_bk_jsonp(text)
    node = (data or {}).get(f"bk_{bk}") if isinstance(data, dict) else None
    if not isinstance(node, dict):
        return None
    try:
        current = float(node.get("11"))
    except (TypeError, ValueError):
        return None
    date = str(node.get("1") or "")
    if not re.fullmatch(r"\d{8}", date) or current <= 0:
        return None
    return {"date": date, "current": current, "name": node.get("name") or ""}


def _parse_bk_last(text: str) -> list:
    """last.js -> [(YYYYMMDD, close)] 升序。data 字段分号分隔每根日线：
    日期,开,高,低,收,量,额,..."""
    data = _parse_bk_jsonp(text)
    raw = (data or {}).get("data") if isinstance(data, dict) else None
    out = []
    for row in (raw or "").split(";"):
        parts = row.split(",")
        if len(parts) >= 5 and re.fullmatch(r"\d{8}", parts[0]):
            try:
                close = float(parts[4])
            except ValueError:
                continue
            if close > 0:
                out.append((parts[0], close))
    return out


def _bk_streak(closes: list) -> int:
    """连涨/连跌天数：收盘序列末端连续同向天数，正=连涨、负=连跌、
    末日平盘或数据不足=0。"""
    if len(closes) < 2:
        return 0
    diffs = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    last = diffs[-1]
    if last == 0:
        return 0
    sign = 1 if last > 0 else -1
    n = 0
    for d in reversed(diffs):
        if d == 0 or (d > 0) != (sign > 0):
            break
        n += 1
    return sign * n


def _bk_index_payload(today, last_rows, today_cn: str):
    """由 today.js + last.js 合成 {date, change_pct, streak, is_today}。
    盘中（today 日期=今日且 last 尚未含今日）现价拼到日线尾，连涨按
    当日方向预估；休市/盘前 today 为上一交易日，涨跌为该日涨跌，
    is_today=False（卡片据此隐藏涨跌，总览带 as_of 展示）。"""
    rows = list(last_rows or [])
    if today and rows and today["date"] == rows[-1][0]:
        rows[-1] = (rows[-1][0], today["current"])
    elif today and (not rows or today["date"] > rows[-1][0]):
        rows.append((today["date"], today["current"]))
    if len(rows) < 2:
        return None
    closes = [c for _, c in rows]
    change = (closes[-1] / closes[-2] - 1) * 100 if closes[-2] else None
    return {"date": rows[-1][0], "change_pct": round(change, 2)
            if change is not None else None,
            "streak": _bk_streak(closes),
            "is_today": bool(today and today["date"] == today_cn
                             and rows[-1][0] == today_cn)}


async def _fetch_bk_last_rows(bk: str) -> list:
    """bk 日线 [(YYYYMMDD, close)]（last.js 约 140 根，当日缓存）。
    拉取失败用昨日缓存兜底，无缓存返回 []。"""
    today_cn = datetime.now(CN_TZ).strftime("%Y%m%d")
    hit = _bk_last_cache.get(bk)
    if hit and hit[0] == today_cn and hit[1]:
        return hit[1]
    last_rows = []
    try:
        resp = await upstream_get(
            f"https://d.10jqka.com.cn/v6/line/bk_{bk}/01/last.js",
            referer="https://q.10jqka.com.cn/", timeout=10)
        last_rows = _parse_bk_last(resp.text)
    except Exception:
        last_rows = []
    if last_rows:
        _cache_put(_bk_last_cache, bk, (today_cn, last_rows), 1024)
        return last_rows
    return hit[1] if hit else []  # 当日拉取失败用昨日缓存日线兜底


async def _fetch_bk_daily_changes(bk: str) -> dict:
    """{YYYY-MM-DD: bk 日涨跌 %}，供 compute_fund_beta 回放 TrueNAV 1.3
    半混合。last.js 140 根覆盖 60 日 β 窗；指数发布前的日期不在表内，
    回放时该主题剔除归一（与回测一致）。"""
    rows = await _fetch_bk_last_rows(bk)
    out = {}
    for (d0, c0), (d1, c1) in zip(rows, rows[1:]):
        if c0:
            out[f"{d1[:4]}-{d1[4:6]}-{d1[6:]}"] = (c1 / c0 - 1) * 100
    return out


async def _fetch_bk_index(bk: str):
    """bk 指数实时涨跌+连涨：today.js 60s 缓存，last.js 当日缓存。
    任一失败返回 None（调用方降级为无涨跌，不空白主题名）。"""
    now = time.time()
    today_cn = datetime.now(CN_TZ).strftime("%Y%m%d")
    async def _today():
        hit = _bk_today_cache.get(bk)
        if hit and now - hit[0] < 60:
            return hit[1]
        today = None
        try:
            resp = await upstream_get(
                f"https://d.10jqka.com.cn/v6/line/bk_{bk}/01/today.js",
                referer="https://q.10jqka.com.cn/", timeout=10)
            today = _parse_bk_today(resp.text, bk)
        except Exception:
            today = None
        _cache_put(_bk_today_cache, bk, (now, today), 1024)
        return today

    today, last_rows = await asyncio.gather(
        _today(), _fetch_bk_last_rows(bk))
    return _bk_index_payload(today, last_rows, today_cn)


def _stock_main_themes(conn, codes=None) -> dict:
    """{股票代码: 主主题 id}。codes=None 取全表。"""
    if codes is not None:
        codes = [c for c in codes if c]
        if not codes:
            return {}
        marks = ",".join("?" * len(codes))
        rows = conn.execute(
            f"SELECT code, theme_id, rank, source FROM stock_theme "
            f"WHERE code IN ({marks})", codes).fetchall()
    else:
        rows = conn.execute(
            "SELECT code, theme_id, rank, source FROM stock_theme").fetchall()
    best = {}
    for r in rows:
        if r["theme_id"] not in _SECTOR_THEME_BY_ID:
            continue
        key = (_SECTOR_SOURCE_PRIORITY.get(r["source"], 9), r["rank"])
        cur = best.get(r["code"])
        if cur is None or key < cur[0]:
            best[r["code"]] = (key, r["theme_id"])
    return {code: tid for code, (_, tid) in best.items()}


def _fund_theme_weights(holdings: list, main_map: dict) -> list:
    """前十大持仓按主主题汇总权重 -> [(theme_id, weight_pct)] 降序。
    权重为占净值 %（前十口径）；无映射的持仓不计。"""
    totals: dict = {}
    for h in holdings or []:
        tid = main_map.get(h.get("code"))
        w = h.get("weight") or 0
        if tid and w:
            totals[tid] = totals.get(tid, 0.0) + w
    order = {t[0]: i for i, t in enumerate(SECTOR_THEME_SEED)}
    return sorted(totals.items(),
                  key=lambda kv: (-kv[1], order.get(kv[0], 999)))


def _sector_display_themes(weights: list) -> list:
    """卡片展示主题（双主题口径，Tristan 2026-12-16 拍板）：第一主题
    占比 <5% 不贴标签（回退粗行业）；第二主题 >=5% 时双显。方案原
    阈值「差距 <2pp 才双显」会让 024481（CPO 30.0 / PCB 27.1，差距
    2.9pp）只显 CPO，与拍板的双主题展示冲突，故双显不看差距。"""
    if not weights or weights[0][1] < _SECTOR_DISPLAY_MIN_TOP:
        return []
    out = [weights[0]]
    if len(weights) > 1 and weights[1][1] >= _SECTOR_DISPLAY_MIN_SECOND:
        out.append(weights[1])
    return out


def _holdings_from_json(raw) -> list:
    try:
        data = json.loads(raw or "[]")
    except Exception:
        return []
    return [h for h in data if isinstance(h, dict) and h.get("code")]


def _recompute_fund_themes(conn=None) -> int:
    """全库 fund_theme 重算（前三主题）：holdings_cache 全部基金按主
    主题权重归属。纯本地计算；返回有归属的基金数。"""
    global _sector_fund_theme_recomputed_at
    own = conn is None
    if own:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
    try:
        main_map = _stock_main_themes(conn)
        rows = conn.execute(
            "SELECT fund_code, holdings_json FROM holdings_cache").fetchall()
        now = time.time()
        conn.execute("DELETE FROM fund_theme")
        n = 0
        for r in rows:
            weights = _fund_theme_weights(
                _holdings_from_json(r["holdings_json"]), main_map)
            if not weights:
                continue
            n += 1
            for rank, (tid, w) in enumerate(weights[:3], 1):
                conn.execute(
                    "INSERT OR REPLACE INTO fund_theme"
                    "(fund_code, theme_id, weight_pct, rank, updated_at) "
                    "VALUES(?,?,?,?,?)", (r["fund_code"], tid, round(w, 2),
                                          rank, now))
        if own:
            conn.commit()
        _sector_fund_theme_recomputed_at = now
        return n
    finally:
        if own:
            conn.close()


def _sync_industry_theme_map(conn) -> int:
    """证监会行业 -> 行业类主题（银行/证券/保险/煤炭等 F10 概念覆盖
    不到的主题）：以 stock_industry 现有缓存为源全量重建 industry 行。"""
    conn.execute("DELETE FROM stock_theme WHERE source='industry'")
    now = time.time()
    n = 0
    for r in conn.execute(
            "SELECT code, industry FROM stock_industry "
            "WHERE industry IS NOT NULL AND industry <> ''"):
        tid = _SECTOR_CSRC_TO_THEME.get(r["industry"])
        if tid:
            conn.execute(
                "INSERT OR REPLACE INTO stock_theme"
                "(code, theme_id, rank, source, fetched_at) "
                "VALUES(?,?,1,'industry',?)", (r["code"], tid, now))
            n += 1
    return n


async def _sync_sina_theme_map() -> int:
    """新浪节点成分 -> stock_theme(sina)：仅锂矿 gn_lk / CXO gn_CXOgn
    两个同花顺无同名指数的主题。分页拉全（封顶主题标注见 index_note）；
    拉取失败保留旧映射。"""
    total = 0
    for tid, _name, _bk, _kind, _al, node, _csrc, _note in SECTOR_THEME_SEED:
        if not node:
            continue
        codes = []
        try:
            for page in range(1, 6):
                resp = await upstream_get(
                    "https://vip.stock.finance.sina.com.cn/quotes_service/"
                    "api/json_v2.php/Market_Center.getHQNodeData"
                    f"?page={page}&num=100&sort=symbol&asc=1&node={node}",
                    referer="https://finance.sina.com.cn/", timeout=10)
                batch = _parse_sina_sector_codes(resp.text)
                codes.extend(batch)
                if len(batch) < 100:
                    break
        except Exception:
            codes = []
        if not codes:
            continue
        now = time.time()
        with db() as conn:
            conn.execute(
                "DELETE FROM stock_theme WHERE source='sina' AND theme_id=?",
                (tid,))
            for code in dict.fromkeys(codes):
                conn.execute(
                    "INSERT OR REPLACE INTO stock_theme"
                    "(code, theme_id, rank, source, fetched_at) "
                    "VALUES(?,?,1,'sina',?)", (code, tid, now))
                total += 1
    return total


class _ThrottledFetch(Exception):
    """同花顺 F10 软限流（200 空概念/熔断抑制）：瞬时失败，短重试，
    不记 fail。"""


def _is_transient_f10_error(e: Exception) -> bool:
    """限流/瞬时失败判定：熔断抑制、软限流空概念、HTTP 403/429/5xx、
    网络传输错误。这类失败与股票本身无关，记 retry 1 小时后重抓；
    其余异常才记 fail（1 天后重试）。"""
    if isinstance(e, _ThrottledFetch):
        return True
    if isinstance(e, _upstream_reg.UpstreamSuppressed):
        return True
    if isinstance(e, httpx.HTTPStatusError):
        status = e.response.status_code if e.response is not None else 0
        return status in (403, 429) or status >= 500
    return isinstance(e, httpx.TransportError)


async def _fetch_stock_concepts(code: str) -> list:
    """同花顺 F10 逐股概念 -> [(theme_id, rank)]（与精选表 clid 交集）。
    限速走登记表 gate_group=f10（与东财 F10 合并限流）；熔断/预算
    抑制转 _ThrottledFetch，调用方按瞬时失败记 retry，不重试轰炸。"""
    try:
        resp = await upstream_get(
            f"https://basic.10jqka.com.cn/{code}/concept.html",
            referer="https://basic.10jqka.com.cn/", timeout=10)
    except _upstream_reg.UpstreamSuppressed as e:
        raise _ThrottledFetch(f"ths f10 suppressed: {code}: {e}") from e
    text = resp.content.decode("gbk", "ignore") if resp.content else resp.text
    concepts = _parse_ths_f10_concepts(text)
    if not concepts:
        # 200 空概念 = 同花顺软限流（真股票 F10 必有概念），瞬时失败。
        raise _ThrottledFetch(f"ths f10 concept empty: {code}")
    out = []
    seen = set()
    for clid, _name, rank in concepts:
        tid = _SECTOR_ALIAS_TO_THEME.get(clid)
        if tid and tid not in seen:
            seen.add(tid)
            out.append((tid, rank))
    return out


def _sector_backfill_candidates(conn, limit: int):
    """待 F10 回填的持仓股代码（优先自选基金持仓，按被自选基金持有
    次数降序），及剩余待回填总数。只纳入 A 股股票代码（ETF/债券等
    无 F10 概念页，永不抓、不记 fail）。已抓且未过期（成功 30 天/
    真失败 1 天/retry 1 小时）的跳过；remaining 含 retry 等待中的，
    否则限流期循环会误判已补齐睡 6 小时。"""
    watch_counts: dict = {}
    for r in conn.execute(
            "SELECT h.holdings_json FROM holdings_cache h "
            "JOIN user_funds u ON u.fund_code = h.fund_code"):
        for h in _holdings_from_json(r["holdings_json"]):
            code = h.get("code") or ""
            if _is_a_share_stock_code(code):
                watch_counts[code] = watch_counts.get(code, 0) + 1
    all_codes = set(watch_counts)
    for r in conn.execute("SELECT holdings_json FROM holdings_cache"):
        for h in _holdings_from_json(r["holdings_json"]):
            code = h.get("code") or ""
            if _is_a_share_stock_code(code):
                all_codes.add(code)
    now = time.time()
    fetched = {r["code"]: (r["fetched_at"], r["status"]) for r in conn.execute(
        "SELECT code, fetched_at, status FROM stock_theme_fetch")}
    pending = []
    retry_waiting = 0
    for code in all_codes:
        hit = fetched.get(code)
        if hit:
            age = now - hit[0]
            if hit[1] == "ok" and age < _SECTOR_F10_TTL:
                continue
            if hit[1] == "retry" and age < _SECTOR_F10_RETRY_TTL:
                retry_waiting += 1
                continue
            if hit[1] not in ("ok", "retry") \
                    and age < _SECTOR_F10_FAIL_TTL:
                continue
        pending.append(code)
    pending.sort(key=lambda c: (-watch_counts.get(c, 0), c))
    return pending[:limit], len(pending) + retry_waiting


async def _sector_backfill_once(limit: int = 300) -> dict:
    """一轮回填：新浪成分（6h 节流）+ 行业映射 + F10 逐股一批 +
    fund_theme 全量重算。后台循环调用，不阻塞启动与请求。"""
    global _sector_sina_synced_at
    stats = {"sina": 0, "industry": 0, "f10_ok": 0, "f10_fail": 0,
             "f10_retry": 0, "remaining": 0, "funds": 0}
    if time.time() - _sector_sina_synced_at >= _SECTOR_SINA_TTL:
        try:
            stats["sina"] = await _sync_sina_theme_map()
            _sector_sina_synced_at = time.time()
        except Exception as e:
            log_error("sector-themes", f"sina sync: {e!r}")
    with db() as conn:
        stats["industry"] = _sync_industry_theme_map(conn)
        batch, remaining = _sector_backfill_candidates(conn, limit)
    stats["remaining"] = remaining

    async def _one(code):
        try:
            themes = await _fetch_stock_concepts(code)
        except Exception as e:
            return code, None, e
        return code, themes, None

    if batch:
        results = await asyncio.gather(*[_one(c) for c in batch])
        now = time.time()
        with db() as conn:
            for code, themes, err in results:
                if err is not None:
                    if _is_transient_f10_error(err):
                        stats["f10_retry"] += 1
                        status = "retry"
                    else:
                        stats["f10_fail"] += 1
                        status = "fail"
                    conn.execute(
                        "INSERT OR REPLACE INTO stock_theme_fetch"
                        "(code, fetched_at, status) VALUES(?,?,?)",
                        (code, now, status))
                    continue
                stats["f10_ok"] += 1
                conn.execute(
                    "DELETE FROM stock_theme WHERE code=? AND source='ths_f10'",
                    (code,))
                for tid, rank in themes:
                    conn.execute(
                        "INSERT OR REPLACE INTO stock_theme"
                        "(code, theme_id, rank, source, fetched_at) "
                        "VALUES(?,?,?,'ths_f10',?)", (code, tid, rank, now))
                conn.execute(
                    "INSERT OR REPLACE INTO stock_theme_fetch"
                    "(code, fetched_at, status) VALUES(?,?,'ok')", (code, now))
        # ok 与真 fail（1 天内不重抓）移出 remaining；retry 仍在等待
        # 中，继续计入防循环误判补齐。
        stats["remaining"] = max(
            0, remaining - stats["f10_ok"] - stats["f10_fail"])
    with db() as conn:
        stats["funds"] = _recompute_fund_themes(conn)
    return stats


async def _sector_theme_loop():
    """细主题映射回填后台循环：启动后 30s 首轮（自选持仓优先），
    还有待回填时每分钟一批，只剩 retry 等待时 5 分钟一查，补齐后
    6 小时一轮增量/过期刷新。"""
    if os.environ.get("SECTOR_THEMES_ENABLED", "1").strip() == "0":
        _wstat("sector_themes", last_result="disabled")
        return
    await asyncio.sleep(30 + random.uniform(0, 5))
    while True:
        try:
            stats = await _sector_backfill_once()
            _wstat("sector_themes", last_run=time.time(),
                   last_result=(f"f10_ok={stats['f10_ok']} "
                                f"f10_fail={stats['f10_fail']} "
                                f"f10_retry={stats['f10_retry']} "
                                f"remaining={stats['remaining']} "
                                f"funds={stats['funds']}"))
            attempted = (stats["f10_ok"] + stats["f10_fail"]
                         + stats["f10_retry"])
            if stats["remaining"] <= 0:
                delay = 6 * 3600
            elif attempted == 0:
                delay = 300  # 只剩 retry 等待中，别 60s 空转重算
            else:
                delay = 60
        except Exception as e:
            log_error("sector-themes", repr(e))
            _wstat("sector_themes", last_run=time.time(),
                   last_result=f"failed: {e!r}")
            print(f"[sector-themes] failed: {e!r}", flush=True)
            delay = 600
        _wstat("sector_themes", next_run=time.time() + delay)
        await asyncio.sleep(delay)


class SectorWatchBody(BaseModel):
    theme_id: str


@app.get("/api/market/sector-overview")
async def market_sector_overview(sort: str = "change",
                                 session: Optional[str] = Cookie(default=None)):
    """板块总览：精选主题 + 指数涨跌/连涨天数 + 基金数（本站已收录
    持仓基金按第一主题归属计数）+ 自选标记。自选置顶，其余按
    sort=change|streak 降序。"""
    uid = current_user_id(session)  # 401 when unauthenticated
    if sort not in ("change", "streak"):
        raise HTTPException(400, "sort 不支持")
    with db() as conn:
        themes = conn.execute(
            "SELECT * FROM sector_theme WHERE enabled=1 "
            "ORDER BY sort_weight").fetchall()
        counts = {r["theme_id"]: r["n"] for r in conn.execute(
            "SELECT theme_id, COUNT(*) AS n FROM fund_theme "
            "WHERE rank=1 GROUP BY theme_id")}
        watched = {r["theme_id"] for r in conn.execute(
            "SELECT theme_id FROM user_sector_watch WHERE user_id=?", (uid,))}
        stale = conn.execute(
            "SELECT MAX(updated_at) AS t FROM fund_theme").fetchone()["t"]
    if (not counts or not stale or time.time() - stale > 86400) and \
            time.time() - _sector_fund_theme_recomputed_at > 60:
        # 首部署/归属过期：本地重算一次（秒级），不在请求里抓上游。
        try:
            with db() as conn:
                _recompute_fund_themes(conn)
                counts = {r["theme_id"]: r["n"] for r in conn.execute(
                    "SELECT theme_id, COUNT(*) AS n FROM fund_theme "
                    "WHERE rank=1 GROUP BY theme_id")}
        except Exception as e:
            log_error("sector-themes", f"overview recompute: {e!r}")
    indexes = await asyncio.gather(
        *[_fetch_bk_index(t["bk_code"]) for t in themes],
        return_exceptions=True)
    items = []
    as_of = None
    for t, idx in zip(themes, indexes):
        idx = idx if isinstance(idx, dict) else None
        if idx and (as_of is None or idx["date"] > as_of):
            as_of = idx["date"]
        items.append({
            "theme_id": t["id"], "name": t["name"], "kind": t["kind"],
            "bk_code": t["bk_code"], "index_note": t["index_note"],
            "change_pct": idx["change_pct"] if idx else None,
            "streak": idx["streak"] if idx else None,
            "fund_count": counts.get(t["id"], 0),
            "watched": t["id"] in watched,
        })
    key_field = "change_pct" if sort == "change" else "streak"
    items.sort(key=lambda x: (not x["watched"],
                              x[key_field] is None,
                              -(x[key_field] or 0),
                              -x["fund_count"]))
    return {"items": items, "total": len(items), "sort": sort,
            "as_of": (f"{as_of[:4]}-{as_of[4:6]}-{as_of[6:]}" if as_of else None),
            "updated_at": now_iso(),
            "fund_count_note": "基金数为本站已收录持仓基金归属计数"
                               "（同一基金只计第一主题，前十持仓口径）"}


@app.post("/api/market/sector-watch")
def market_sector_watch_add(body: SectorWatchBody,
                            session: Optional[str] = Cookie(default=None)):
    uid = current_user_id(session)  # 401 when unauthenticated
    with db() as conn:
        row = conn.execute(
            "SELECT id FROM sector_theme WHERE id=? AND enabled=1",
            (body.theme_id,)).fetchone()
        if not row:
            raise HTTPException(404, "主题不存在")
        conn.execute(
            "INSERT OR IGNORE INTO user_sector_watch"
            "(user_id, theme_id, created_at) VALUES(?,?,?)",
            (uid, body.theme_id, now_iso()))
    return {"ok": True, "theme_id": body.theme_id, "watched": True}


@app.delete("/api/market/sector-watch")
def market_sector_watch_remove(theme_id: str,
                               session: Optional[str] = Cookie(default=None)):
    uid = current_user_id(session)  # 401 when unauthenticated
    with db() as conn:
        conn.execute(
            "DELETE FROM user_sector_watch WHERE user_id=? AND theme_id=?",
            (uid, theme_id))
    return {"ok": True, "theme_id": theme_id, "watched": False}


@app.get("/api/market/us")
async def market_us(session: Optional[str] = Cookie(default=None)):
    current_user_id(session)  # 401 when unauthenticated
    payload, stale = await _market_us_payload()
    return {**payload, "stale": stale}


@app.get("/api/market/cn")
async def market_cn(session: Optional[str] = Cookie(default=None)):
    current_user_id(session)  # 401 when unauthenticated
    payload, stale = await _market_cn_payload()
    return {**payload, "stale": stale}


@app.get("/api/market/etf-flow")
async def market_etf_flow(session: Optional[str] = Cookie(default=None)):
    """宽基资金 evidence-card payload (decision layer). Headline numbers
    are the latest COMPLETE day (20/20 coverage); a newer partial day is
    reported as pending_* with its coverage and never padded into the
    headline. Amounts in yuan; f5/hs300 legs are fractions, f5_pct 0-100."""
    current_user_id(session)  # 401 when unauthenticated
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM etf_flow_agg ORDER BY date DESC LIMIT 40").fetchall()
        index = {r["date"]: r["hs300_close"] for r in conn.execute(
            "SELECT date, hs300_close FROM etf_flow_index"
            " ORDER BY date DESC LIMIT 40")}
    complete = [r for r in rows if r["complete"]]
    pending = rows[0] if rows and not rows[0]["complete"] else None
    same_progress = await _etf_flow_same_progress()
    base = {
        "pending_date": pending["date"] if pending else None,
        "pending_coverage": pending["coverage"] if pending else None,
        "same_progress": same_progress,
        "updated_at": now_iso(),
    }
    if not complete:
        return {**base, "date": None,
                "coverage": pending["coverage"] if pending else 0,
                "complete": False, "net_flow": None, "top": None,
                "flow_5d": None, "f5": None, "f5_pct": None,
                "hs300_close": None, "hs300_5d": None, "hs300_20d": None,
                "state": None, "tail_ratio": None, "day_amount": None,
                "series30": []}
    head = complete[0]
    flow_5d = None
    if len(rows) >= 5 and all(r["complete"] for r in rows[:5]) \
            and rows[0]["date"] == head["date"]:
        flow_5d = round(sum(r["net_flow"] for r in rows[:5]))
    def _r(v, nd):
        return round(v, nd) if v is not None else None
    return {**base,
            "date": head["date"], "coverage": head["coverage"],
            "complete": True,
            "net_flow": round(head["net_flow"]),
            "top": {"code": head["top_code"], "name": head["top_name"],
                    "net_flow": round(head["top_flow"])},
            "flow_5d": flow_5d,
            "f5": _r(head["f5"], 6), "f5_pct": _r(head["f5_pct"], 1),
            "hs300_close": index.get(head["date"]),
            "hs300_5d": _r(head["hs300_5d"], 6),
            "hs300_20d": _r(head["hs300_20d"], 6),
            "state": head["state"],
            "tail_ratio": _r(head["tail_ratio"], 4),
            "day_amount": round(head["day_amount"])
            if head["day_amount"] is not None else None,
            "series30": [{"date": r["date"],
                          "net_flow": round(r["net_flow"])}
                         for r in reversed(complete[:30])]}



@app.get("/api/market/barometer")
def market_barometer(session: Optional[str] = Cookie(default=None)):
    """大A晴雨表（宝妈·小白·散户社区情绪）：latest + history + status。
    无数据时 latest=null、history=[]、status=empty，形状不变。"""
    current_user_id(session)  # 401 when unauthenticated
    with db() as conn:
        return _barometer_store.api_payload(conn, datetime.now(CN_TZ))


def _flow_board_response(payload: dict, stale: bool, kind: str) -> dict:
    """资金流榜统一响应：来源/口径随 payload 原子切换并明确标注。
    旧缓存（双源接入前落库、无 source 字段）是东财口径，按东财标注。"""
    cfg = _SECTOR_FLOW_KINDS.get(kind) or {}
    return {"updated_at": payload["updated_at"],
            "total": len(payload["items"]), "stale": stale,
            "kind": payload.get("kind", kind),
            "source": payload.get("source", "eastmoney"),
            "source_label": payload.get(
                "source_label", cfg.get("em_label", "东方财富")),
            "caliber": payload.get("caliber", _EM_FLOW_CALIBER),
            "fallback": bool(payload.get("fallback")),
            "total_boards": payload.get("total_boards"),
            "items": [{"rank": i + 1, **x}
                      for i, x in enumerate(payload["items"])]}


@app.get("/api/rank/sector-flow")
async def rank_sector_flow(kind: str = "industry",
                           session: Optional[str] = Cookie(default=None)):
    current_user_id(session)
    if kind not in _SECTOR_FLOW_KINDS:
        raise HTTPException(400, "kind 不支持")
    # 行业/概念分开缓存：两类板块与两源口径都不混在同一 payload 里。
    key = "sector_flow" if kind == "industry" else "sector_flow_concept"
    got = await _board_payload(
        key, SECTOR_FLOW_TTL, lambda kind=kind: _compute_sector_flow(kind))
    if got is None:
        return _warming_response(key)
    payload, stale = got
    return _flow_board_response(payload, stale, kind)


@app.get("/api/rank/stock-flow")
async def rank_stock_flow(session: Optional[str] = Cookie(default=None)):
    current_user_id(session)
    got = await _board_payload("stock_flow", STOCK_FLOW_TTL,
                               _compute_stock_flow)
    if got is None:
        return _warming_response("stock_flow")
    payload, stale = got
    return _flow_board_response(payload, stale, "stock")


@app.get("/api/rank/returns")
async def rank_returns(period: str = "1y", cat: str = "all",
                       session: Optional[str] = Cookie(default=None)):
    current_user_id(session)
    if period not in PERIOD_FIELDS:
        raise HTTPException(400, "period 不支持")
    if cat not in RANK_CATS:
        cat = "all"
    key = "returns_all" if cat == "all" else f"returns_{cat}"
    got = await _board_payload(key, RETURNS_TTL,
                               lambda cat=cat: _compute_returns_payload(cat))
    if got is None:
        return _warming_response(key)
    payload, stale = got
    field = PERIOD_FIELDS[period]
    rows = sorted(payload["rows"], key=lambda r: (r[field] is None, -(r[field] or 0)))
    items = []
    for i, r in enumerate(rows[:30]):
        items.append({"rank": i + 1, **{k: r[k] for k in
                      ("code", "name", "date", "nav", "daily", "w1", "m1", "m3", "m6", "y1", "ytd")}})
    return {"period": period, "cat": cat, "updated_at": payload["updated_at"],
            "total": len(payload["rows"]), "stale": stale, "items": items}


@app.get("/api/rank/qdii-us")
async def rank_qdii_us(session: Optional[str] = Cookie(default=None)):
    current_user_id(session)
    got = await _board_payload("qdii_us_v3", QDII_US_TTL, compute_qdii_us)
    if got is None:
        return _warming_response("qdii_us_v3")
    payload, stale = got
    items = [{"rank": i + 1, **x} for i, x in enumerate(payload["items"])]
    return {"updated_at": payload["updated_at"], "total": payload["total"], "stale": stale,
            "excluded_low_coverage": payload.get("excluded_low_coverage", 0), "items": items}


def _vol2_key(cat: str) -> str:
    return "vol3_top" if cat == "all" else f"vol3_{cat}"


async def _vol2_board(cat: str, window: str, sort_field: str, reverse: bool):
    """Shared vol/ratio board logic (v1.4.0): serve the vol2_<cat> cache,
    flatten the chosen window's metrics, sort, top 30. Returns a warming
    JSONResponse when the cache is not ready yet."""
    if window not in VOL_WINDOWS:
        window = "1y"
    key = _vol2_key(cat)
    got = await _board_payload(key, VOL_TTL,
                               lambda cat=cat: compute_vol2(cat))
    if got is None:
        return _warming_response(key)
    payload, stale = got
    rows = []
    for x in payload["items"]:
        m = (x.get("w") or {}).get(window)
        if not m or m.get(sort_field) is None:
            continue
        rows.append({"code": x["code"], "name": x["name"],
                     "vol": m["vol"], "ret": m["ret"], "ratio": m["ratio"],
                     "y1": x.get("y1"), "periods_hit": x.get("periods_hit"),
                     "adjusted": x.get("adjusted", True)})
    rows.sort(key=lambda r: r[sort_field], reverse=reverse)
    items = [{"rank": i + 1, **r} for i, r in enumerate(rows[:30])]
    return {"cat": payload.get("cat", cat), "window": window,
            "updated_at": payload["updated_at"], "total": payload["total"],
            "pool_size": payload.get("pool_size", payload["total"]),
            "stale": stale, "items": items}


@app.get("/api/rank/vol")
@app.get("/api/rank/qdii-vol")  # legacy alias (pre-v1.2.0 path)
async def rank_vol(cat: str = "all", window: str = "1y",
                   session: Optional[str] = Cookie(default=None)):
    current_user_id(session)
    if cat not in RANK_CATS:
        cat = "all"
    # ascending: lower volatility ranks first (v1.4.0)
    return await _vol2_board(cat, window, "vol", reverse=False)


@app.get("/api/rank/ratio")
async def rank_ratio(cat: str = "all", window: str = "1y",
                     session: Optional[str] = Cookie(default=None)):
    current_user_id(session)
    if cat not in RANK_CATS:
        cat = "all"
    # descending: higher return-per-volatility ranks first (v1.4.0)
    return await _vol2_board(cat, window, "ratio", reverse=True)


@app.get("/")
def index():
    # no-cache: browsers must revalidate index.html on every load so frontend
    # updates take effect immediately after deployment (no stale cached page)
    return FileResponse(STATIC_DIR / "index.html",
                        headers={"Cache-Control": "no-cache, must-revalidate"})


init_db()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "8000")))
