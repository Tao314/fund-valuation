"""大A晴雨表存储层：fund 现有 SQLite 内的三张表 + 历史迁移 + 接口载荷。

一个数据库一个端口（Tristan 定）：日度读数、72h 源缓存、新浪/同花顺
论坛编号映射都进 fund.db，不再起 sj2:6000 独立服务。建表 DDL 由
app.init_db 执行（ensure_tables 供 runner/测试独立使用，同一份 DDL）。

历史迁移：首次运行（日度表为空）尝试从旧服务 http://127.0.0.1:6000
拉 history.json / data.js 导入；已存在日期不覆盖（INSERT OR IGNORE），
方法版本保留原 methodology 并在 detail_json 标记 imported_from。
拉不到从零开始，不阻塞。
"""
from __future__ import annotations

import json
import sqlite3
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Mapping, Optional, Sequence

from .trading_calendar import is_trading_day, latest_trading_day

CN_TZ = timezone(timedelta(hours=8))
METHOD_VERSION = "community_text_four_channel_grassroots_three_trading_day_v3"
SIGNAL_KEYS = ("optimism", "fomo", "panic", "newcomer", "intensity", "attention")
CHANNEL_KEYS = ("eastmoney", "sina", "ths", "tgb")
LEGACY_BASE = "http://127.0.0.1:6000"
LEGACY_PATHS = ("/history.json", "/data/history.json", "/data.js")

DDL = (
    """CREATE TABLE IF NOT EXISTS barometer_daily(
        date TEXT PRIMARY KEY,
        composite REAL, baoma REAL, xiaobai REAL, sanhu REAL,
        ch_eastmoney REAL, ch_sina REAL, ch_ths REAL, ch_tgb REAL,
        coverage REAL, confidence REAL,
        sample_posts INTEGER, source_count INTEGER,
        method_version TEXT,
        signals_json TEXT, detail_json TEXT,
        updated_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS barometer_source_cache(
        source_key TEXT PRIMARY KEY,
        platform TEXT,
        payload_json TEXT NOT NULL,
        fetched_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS barometer_forum_map(
        kind TEXT NOT NULL, map_key TEXT NOT NULL,
        value_json TEXT NOT NULL, updated_at TEXT NOT NULL,
        PRIMARY KEY(kind, map_key))""",
    """CREATE TABLE IF NOT EXISTS barometer_meta(
        key TEXT PRIMARY KEY, value TEXT)""",
)


def ensure_tables(conn: sqlite3.Connection) -> None:
    for stmt in DDL:
        conn.execute(stmt)


def _f(value) -> Optional[float]:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _i(value) -> Optional[int]:
    try:
        return int(float(value)) if value is not None else None
    except (TypeError, ValueError):
        return None


def upsert_daily(conn: sqlite3.Connection, row: Mapping[str, object],
                 *, overwrite: bool = True) -> bool:
    """写一日读数。overwrite=True（本机实测）同日覆盖幂等；
    overwrite=False（历史导入）已存在日期不覆盖。返回是否写入。"""
    signals = {k: _f((row.get("signals") or {}).get(k)) for k in SIGNAL_KEYS}
    channels = row.get("channels") or {}
    values = (
        str(row["date"]), _f(row.get("composite")), _f(row.get("baoma")),
        _f(row.get("xiaobai")), _f(row.get("sanhu")),
        _f(channels.get("eastmoney")), _f(channels.get("sina")),
        _f(channels.get("ths")), _f(channels.get("tgb")),
        _f(row.get("coverage")), _f(row.get("confidence")),
        _i(row.get("sample_posts")), _i(row.get("source_count")),
        str(row.get("method_version") or METHOD_VERSION),
        json.dumps(signals, ensure_ascii=False),
        json.dumps(row.get("detail") or {}, ensure_ascii=False),
        str(row.get("updated_at") or datetime.now(CN_TZ).isoformat()),
    )
    verb = "INSERT OR REPLACE" if overwrite else "INSERT OR IGNORE"
    cur = conn.execute(
        f"{verb} INTO barometer_daily(date, composite, baoma, xiaobai, sanhu,"
        " ch_eastmoney, ch_sina, ch_ths, ch_tgb, coverage, confidence,"
        " sample_posts, source_count, method_version, signals_json,"
        " detail_json, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        values)
    return cur.rowcount > 0


def snapshot_to_row(snapshot: Mapping[str, object]) -> Dict[str, object]:
    """pipeline.build_snapshot 结果 -> 日度行。"""
    point = dict(snapshot.get("historyPoint") or {})
    diag = snapshot.get("diagnostics") or {}
    return {
        "date": point.get("date") or snapshot.get("marketDate"),
        "composite": (snapshot.get("scores") or {}).get("composite"),
        "baoma": (snapshot.get("scores") or {}).get("baoma"),
        "xiaobai": (snapshot.get("scores") or {}).get("novice"),
        "sanhu": (snapshot.get("scores") or {}).get("retail"),
        "channels": snapshot.get("channels") or {},
        "coverage": point.get("coverage", diag.get("coverage")),
        "confidence": point.get("confidence", snapshot.get("confidence")),
        "sample_posts": point.get("samplePosts", diag.get("allSamplePosts")),
        "source_count": point.get("sourceCount", diag.get("sourceCount")),
        "method_version": point.get("methodology") or METHOD_VERSION,
        "signals": snapshot.get("signals") or {},
        "detail": {
            "history_point": point,
            "diagnostics": {k: diag.get(k) for k in (
                "platformCount", "freshSourceCount", "cachedSourceCount",
                "configuredSourceCount", "availableSectorCount",
                "configuredSectorCount", "fairnessModelVersion",
                "sectorCatalogId", "calendarMode")},
            "failures": list(snapshot.get("failures") or [])[:20],
        },
        "updated_at": snapshot.get("updatedAt"),
    }


def load_history_points(conn: sqlite3.Connection) -> List[Dict[str, object]]:
    """给 pipeline.prepare_history/stabilize 用的历史点（detail 内原样）。"""
    points = []
    for r in conn.execute(
            "SELECT date, detail_json FROM barometer_daily ORDER BY date"):
        try:
            detail = json.loads(r[1] or "{}")
        except json.JSONDecodeError:
            detail = {}
        point = detail.get("history_point")
        if isinstance(point, dict) and point.get("date"):
            points.append(point)
    return points


# ---------------------------------------------------------- source cache
def save_source_cache(conn: sqlite3.Connection,
                      serialized: Mapping[str, Mapping[str, object]]) -> None:
    conn.executemany(
        "INSERT OR REPLACE INTO barometer_source_cache"
        "(source_key, platform, payload_json, fetched_at) VALUES (?,?,?,?)",
        [(key, str(src.get("platform") or ""),
          json.dumps(src, ensure_ascii=False), src.get("fetchedAt"))
         for key, src in serialized.items()])


def load_source_cache_raw(conn: sqlite3.Connection) -> Dict[str, object]:
    raw: Dict[str, object] = {}
    for key, payload in conn.execute(
            "SELECT source_key, payload_json FROM barometer_source_cache"):
        try:
            raw[key] = json.loads(payload)
        except json.JSONDecodeError:
            continue
    return raw


def prune_source_cache(conn: sqlite3.Connection, now: datetime) -> None:
    """72h 兜底之外直接删，避免源缓存无限长。"""
    cutoff = (now - timedelta(hours=72)).isoformat()
    conn.execute(
        "DELETE FROM barometer_source_cache"
        " WHERE fetched_at IS NULL OR fetched_at < ?", (cutoff,))


# ---------------------------------------------------------- forum mappings
def save_forum_maps(conn: sqlite3.Connection, sina_bids: Mapping[str, object],
                    ths_config: Mapping[str, object]) -> None:
    now = datetime.now(CN_TZ).isoformat()
    rows = [("sina_bid", str(k), json.dumps(v, ensure_ascii=False), now)
            for k, v in sina_bids.items()]
    rows += [("ths_config", str(k), json.dumps(v, ensure_ascii=False), now)
             for k, v in ths_config.items()]
    if rows:
        conn.executemany(
            "INSERT OR REPLACE INTO barometer_forum_map"
            "(kind, map_key, value_json, updated_at) VALUES (?,?,?,?)", rows)


def load_forum_maps(conn: sqlite3.Connection):
    sina: Dict[str, object] = {}
    ths: Dict[str, object] = {}
    for kind, key, value in conn.execute(
            "SELECT kind, map_key, value_json FROM barometer_forum_map"):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            continue
        (sina if kind == "sina_bid" else ths)[key] = parsed
    return sina, ths


# ---------------------------------------------------------- history import
def parse_legacy_payload(text: str) -> List[Dict[str, object]]:
    """解析旧服务 history.json（list 或 {history:[...]}）或
    data.js（window.INDEX_DATA = {...};）为历史点列表。"""
    body = (text or "").strip()
    if body.startswith("window."):
        body = body.split("=", 1)[1].strip().rstrip(";").strip()
    data = json.loads(body)
    if isinstance(data, dict):
        data = data.get("history") or []
    if not isinstance(data, list):
        return []
    return [p for p in data if isinstance(p, dict)]


def legacy_point_to_row(point: Mapping[str, object]) -> Optional[Dict[str, object]]:
    day = str(point.get("date") or "")
    try:
        date.fromisoformat(day)
    except ValueError:
        return None
    if _f(point.get("composite")) is None:
        return None
    channels = point.get("channels") if isinstance(point.get("channels"), Mapping) else {}
    return {
        "date": day,
        "composite": point.get("composite"),
        "baoma": point.get("baoma"),
        "xiaobai": point.get("novice", point.get("xiaobai")),
        "sanhu": point.get("retail", point.get("sanhu")),
        "channels": {
            "eastmoney": channels.get("eastmoney"),
            "sina": channels.get("sina"),
            "ths": channels.get("ths"),
            "tgb": channels.get("tgb", channels.get("taoguba")),
        },
        "coverage": point.get("coverage"),
        "confidence": point.get("confidence"),
        "sample_posts": point.get("samplePosts", point.get("sample_posts")),
        "source_count": point.get("sourceCount", point.get("source_count")),
        "method_version": point.get("methodology") or "legacy_imported",
        "signals": point.get("signals") or {},
        "detail": {"history_point": dict(point),
                   "imported_from": "legacy_6000"},
        "updated_at": point.get("capturedAt") or datetime.now(CN_TZ).isoformat(),
    }


def import_history_points(conn: sqlite3.Connection,
                          points: Sequence[Mapping[str, object]]) -> int:
    """幂等导入：已存在日期不覆盖。返回新写入条数。"""
    written = 0
    for point in points:
        row = legacy_point_to_row(point)
        if row and upsert_daily(conn, row, overwrite=False):
            written += 1
    return written


def fetch_legacy_history(base: str = LEGACY_BASE, timeout: float = 3.0):
    """从旧 6000 服务拉历史；全部失败返回 None（不阻塞、从零开始）。"""
    for path in LEGACY_PATHS:
        try:
            req = urllib.request.Request(
                base.rstrip("/") + path,
                headers={"User-Agent": "fund-valuation-barometer-import"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                text = resp.read().decode("utf-8", errors="replace")
            points = parse_legacy_payload(text)
            if points:
                return points
        except (urllib.error.URLError, OSError, ValueError):
            continue
    return None


def maybe_import_legacy(conn: sqlite3.Connection, fetch=fetch_legacy_history) -> int:
    """日度表为空时尝试导入旧历史；已有数据直接跳过。"""
    count = conn.execute("SELECT COUNT(*) FROM barometer_daily").fetchone()[0]
    if count:
        return 0
    points = fetch()
    if not points:
        return 0
    written = import_history_points(conn, points)
    if written:
        conn.execute(
            "INSERT OR REPLACE INTO barometer_meta(key, value) VALUES"
            " ('legacy_imported_at', ?)",
            (datetime.now(CN_TZ).isoformat(),))
    return written


# ---------------------------------------------------------- API payload
def _row_channels(r) -> Dict[str, Optional[float]]:
    return {"eastmoney": r["ch_eastmoney"], "sina": r["ch_sina"],
            "ths": r["ch_ths"], "tgb": r["ch_tgb"]}


def api_payload(conn: sqlite3.Connection, now: Optional[datetime] = None,
                history_limit: int = 365) -> Dict[str, object]:
    """GET /api/market/barometer 载荷。无数据形状不变、数值 null。

    status: empty=无任何读数；pending=最新读数落后于应有交易日
    （今日交易日且已过16:30则应有今日，否则应有最近交易日）；
    ok=已是应有最新。latest 在 pending 时仍返回旧读数并带日期。
    """
    now = now or datetime.now(CN_TZ)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM barometer_daily ORDER BY date DESC LIMIT ?",
        (history_limit,)).fetchall()
    history = [{
        "date": r["date"], "composite": r["composite"],
        "baoma": r["baoma"], "xiaobai": r["xiaobai"], "sanhu": r["sanhu"],
        "channels": _row_channels(r),
        "coverage": r["coverage"], "confidence": r["confidence"],
        "sample_posts": r["sample_posts"], "source_count": r["source_count"],
    } for r in reversed(rows)]
    if not rows:
        return {"latest": None, "history": [], "status": "empty"}
    head = rows[0]
    try:
        signals = json.loads(head["signals_json"] or "{}")
    except json.JSONDecodeError:
        signals = {}
    latest = {
        "date": head["date"], "composite": head["composite"],
        "baoma": head["baoma"], "xiaobai": head["xiaobai"],
        "sanhu": head["sanhu"], "channels": _row_channels(head),
        "coverage": head["coverage"], "confidence": head["confidence"],
        "sample_posts": head["sample_posts"],
        "source_count": head["source_count"],
        "signals": {k: signals.get(k) for k in SIGNAL_KEYS},
        "method_version": head["method_version"],
        "updated_at": head["updated_at"],
    }
    today = now.date()
    if is_trading_day(today) and (now.hour, now.minute) >= (16, 30):
        expected = today
    elif is_trading_day(today):
        expected = latest_trading_day(today - timedelta(days=1))
    else:
        expected = latest_trading_day(today)
    status = "ok" if head["date"] >= expected.isoformat() else "pending"
    return {"latest": latest, "history": history, "status": status}
