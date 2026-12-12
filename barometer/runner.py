"""大A晴雨表单轮运行：迁移导入 -> 载缓存/映射 -> 采集打分 -> 落库。

同步函数，app 后台循环用 asyncio.to_thread 调用；抓取并发封顶与
至少3渠道才写等口径在 pipeline.build_snapshot 内原样保留。失败抛
异常由调用方记 _wstat/log_error，当日不写半成品（源缓存可先行落库
供 45 分钟内续跑，与原脚本一致）。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional

from . import common, fetchers, pipeline, store


def run_once(db_path, now: Optional[datetime] = None,
             build_snapshot=None, fetch_legacy=None) -> dict:
    now = now or common.now_cn()
    build_snapshot = build_snapshot or pipeline.build_snapshot
    conn = sqlite3.connect(str(db_path))
    try:
        store.ensure_tables(conn)
        imported = store.maybe_import_legacy(
            conn, fetch=fetch_legacy or store.fetch_legacy_history)
        conn.commit()

        sina, ths = store.load_forum_maps(conn)
        fetchers.SINA_BIDS.clear()
        fetchers.SINA_BIDS.update(sina)
        fetchers.THS_CONFIG.clear()
        fetchers.THS_CONFIG.update(ths)
        cached = fetchers.restore_forum_cache(store.load_source_cache_raw(conn))
        history = store.load_history_points(conn)

        def persist_cache(serialized):
            with sqlite3.connect(str(db_path)) as c:
                store.ensure_tables(c)
                store.save_source_cache(c, serialized)

        def persist_mappings(sina_bids, ths_config):
            with sqlite3.connect(str(db_path)) as c:
                store.ensure_tables(c)
                store.save_forum_maps(c, sina_bids, ths_config)

        snapshot = build_snapshot(
            now=now, cached=cached, history=history,
            persist_cache=persist_cache, persist_mappings=persist_mappings)
        row = store.snapshot_to_row(snapshot)
        store.upsert_daily(conn, row, overwrite=True)
        store.save_forum_maps(conn, fetchers.SINA_BIDS, fetchers.THS_CONFIG)
        store.prune_source_cache(conn, now)
        conn.commit()
        return {
            "date": row["date"], "composite": row["composite"],
            "confidence": row["confidence"],
            "sample_posts": row["sample_posts"],
            "source_count": row["source_count"],
            "imported": imported,
            "failures": len(snapshot.get("failures") or []),
        }
    finally:
        conn.close()


def import_legacy_only(db_path, fetch_legacy=None) -> int:
    """启动时尝试导入旧 6000 服务历史（表非空即跳过，幂等）。"""
    conn = sqlite3.connect(str(db_path))
    try:
        store.ensure_tables(conn)
        written = store.maybe_import_legacy(
            conn, fetch=fetch_legacy or store.fetch_legacy_history)
        conn.commit()
        return written
    finally:
        conn.close()
