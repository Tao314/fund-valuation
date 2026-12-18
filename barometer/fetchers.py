# Ported from china-retail-barometer (MIT License).
# Copyright (c) 2026 Contributors
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in
# all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
# FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS
# IN THE SOFTWARE.
"""晴雨表四渠道 fetcher：东财股吧/新浪/同花顺/淘股吧。

只读公开社区页面，urllib 同步抓取（由 pipeline 的线程池并发，封顶
东财10/新浪5/同花顺3/淘股吧6），UA 伪装、无 Cookie、不绕登录/验证码，
与原脚本一致。论坛编号映射（SINA_BIDS/THS_CONFIG）由 store.py 从
SQLite 载入/回写，不再落文件。

上游统一管理（2026-12-18）：每次 HTTP 尝试经 upstream_registry
manager 放行/记账（baro_* 登记：预算/并发/熔断/降速），与估值侧
同一事实源；被抑制快速失败、不重试。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Dict, List, Mapping, Tuple

import upstream_registry as _upstream_reg

from . import common
from .lexicon import *  # noqa: F401,F403
from .common import *  # noqa: F401,F403
from .sector_catalog import SECTORS

THS_API_BASE: str | None = None


def request_text(
    url: str,
    platform: str,
    attempts: int = 2,
    timeout: int = 12,
) -> str:
    referers = {
        "eastmoney": "https://guba.eastmoney.com/",
        "sina": "https://guba.sina.cn/",
        "ths": "https://t.10jqka.com.cn/",
        "taoguba": "https://www.tgb.cn/quotes/",
    }
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36",
        "Referer": referers.get(platform, "https://www.baidu.com/"),
        "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Accept-Encoding": "identity",
        "Connection": "close",
    }
    source_key = _upstream_reg.classify(url)
    last_error: Exception | None = None
    for attempt in range(attempts):
        ticket = None
        try:
            ticket = _upstream_reg.manager.acquire_sync(
                source_key, url, max_wait=30)
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = response.read()
                charset = response.headers.get_content_charset() or "utf-8"
                try:
                    text = body.decode(charset)
                except (LookupError, UnicodeDecodeError):
                    text = body.decode("utf-8", errors="replace")
            _upstream_reg.manager.record(source_key, True, ticket=ticket)
            return text
        except _upstream_reg.UpstreamSuppressed as exc:
            # 熔断/预算抑制：快速失败走 pipeline 的单源失败处理，不重试。
            raise RuntimeError(f"读取失败：{url} ({exc})") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            _upstream_reg.manager.record(
                source_key, False, f"{type(exc).__name__}: {exc}", ticket)
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(1.2 * (2 ** attempt))
        finally:
            _upstream_reg.manager.release(ticket)
    raise RuntimeError(f"读取失败：{url} ({last_error})")


def request_json(url: str, platform: str, attempts: int = 2, timeout: int = 12) -> Dict[str, object]:
    try:
        payload = json.loads(request_text(url, platform, attempts=attempts, timeout=timeout))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{PLATFORM_NAMES.get(platform, platform)} 返回了非 JSON 内容") from exc
    if not isinstance(payload, dict):
        raise RuntimeError(f"{PLATFORM_NAMES.get(platform, platform)} 返回结构异常")
    return payload


def fetch_eastmoney(spec: Mapping[str, object]) -> Dict[str, object]:
    code = str(spec["code"])
    label = str(spec["name"])
    source_key = str(spec["key"])
    page_url = f"https://guba.eastmoney.com/list,{code}.html"
    all_rows: List[Dict[str, object]] = []
    raw_times: List[datetime] = []
    raw_rows = 0
    page_count = 0
    cap_hit: bool | None = False
    coverage_status = "unknown"
    pagination_mode = "page"
    target_reached = False

    for page_number in range(1, COLLECTOR_PAGE_LIMIT + 1):
        payload: Dict[str, object] | None = None
        last_error: Exception | None = None
        query = urllib.parse.urlencode({
            "code": code,
            "sorttype": 1,
            "ps": EASTMONEY_PAGE_SIZE,
            "p": page_number,
            "from": "CommonBaPost",
            "deviceid": "2f7f40de-2fb0-4d84-8a31-111111111111",
            "version": 200,
            "product": "Guba",
            "plat": "Web",
        })
        api_url = "https://gbapi.eastmoney.com/webarticlelist/api/Article/Articlelist?" + query
        for attempt in range(3):
            try:
                candidate = request_json(api_url, "eastmoney", attempts=1, timeout=10)
                message = str(candidate.get("me") or "").strip()
                rows_value = candidate.get("re")
                # Quiet boards use this terminal marker even on page one.
                if message == "到底啦":
                    payload = {**candidate, "re": rows_value if isinstance(rows_value, list) else []}
                    break
                if not isinstance(rows_value, list):
                    raise RuntimeError(str(candidate.get("me") or "帖子列表为空"))
                if message not in ("", "操作成功"):
                    raise RuntimeError(message)
                payload = candidate
                break
            except RuntimeError as exc:
                last_error = exc
                if attempt < 2:
                    time.sleep(1.0 + attempt)

        if payload is None:
            # The public HTML fallback only exposes one embedded page.  It is
            # useful as a last resort, but is explicitly marked as completeness
            # unknown instead of pretending the three-day window was traversed.
            if page_number > 1:
                raise RuntimeError(str(last_error or f"{label} 第 {page_number} 页读取失败"))
            try:
                page = request_text(page_url, "eastmoney", attempts=1, timeout=10)
                if "身份核实" in page:
                    raise RuntimeError(f"{label} 触发站点临时身份核实")
                matched = re.search(r"var\s+article_list\s*=\s*(\{.*?\});", page, re.DOTALL)
                if not matched:
                    raise RuntimeError(f"{label} 页面没有公开帖子列表")
                payload = json.loads(matched.group(1))
                pagination_mode = "html_single_page_fallback"
                cap_hit = None
            except (RuntimeError, json.JSONDecodeError) as exc:
                raise RuntimeError(str(last_error or exc)) from exc

        rows = payload.get("re") if isinstance(payload.get("re"), list) else []
        page_count += 1
        raw_rows += len(rows)
        page_times: List[datetime] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            all_rows.append(row)
            observed = parse_time(row.get("post_publish_time"))
            if observed is not None:
                raw_times.append(observed)
                page_times.append(observed)

        reached_target = page_reaches_third_scoring_day(page_times)
        total_count = safe_int(payload.get("count"), 0)
        source_exhausted = (
            not rows
            or len(rows) < EASTMONEY_PAGE_SIZE
            or (total_count > 0 and total_count <= page_number * EASTMONEY_PAGE_SIZE)
        )
        if reached_target:
            target_reached = True
            coverage_status = "third_trading_day_reached"
            break
        if pagination_mode != "page":
            coverage_status = "single_page_fallback_unknown"
            break
        if source_exhausted:
            coverage_status = "source_exhausted_before_third_trading_day"
            break
        if page_number == COLLECTOR_PAGE_LIMIT:
            cap_hit = True
            coverage_status = "page_cap_reached_before_third_trading_day"

    posts: List[Dict[str, object]] = []
    author_day_counts: Dict[Tuple[str, str], int] = defaultdict(int)
    seen_ids: set[str] = set()
    for row in all_rows:
        if safe_int(row.get("post_type"), -1) != 0:
            continue
        nickname = str(row.get("user_nickname") or "").strip()
        if not nickname or str(row.get("post_source_id") or "").strip():
            continue
        if any(word in nickname for word in AUTHOR_BLOCK_WORDS):
            continue
        user_key = str(row.get("user_id") or nickname)
        text = clean_text(row.get("post_title"))
        published = parse_time(row.get("post_publish_time"))
        if not valid_text(text) or published is None:
            continue
        post_id = str(row.get("post_id") or normalize_text(text))
        if post_id in seen_ids:
            continue
        seen_ids.add(post_id)
        if not author_daily_admit(author_day_counts, user_key, published):
            continue
        posts.append(make_post(
            post_id=post_id,
            text=text,
            published=published,
            comments=row.get("post_comment_count"),
            clicks=row.get("post_click_count"),
            likes=0,
            source_key=source_key,
            source_code=code,
            source_name=label,
            platform="eastmoney",
            author_key=user_key,
        ))
    return {
        "key": source_key,
        "code": code,
        "name": label,
        "platform": "eastmoney",
        "url": page_url,
        "posts": posts,
        "fetchedAt": common.NOW.isoformat(),
        "fresh": True,
        **collection_metadata(
            raw_times=raw_times,
            posts=posts,
            raw_rows=raw_rows,
            page_count=page_count,
            cap_hit=cap_hit,
            chronological=True,
            fresh_fetched_now=True,
            fetched_at=common.NOW,
            third_day_reached=target_reached,
        ),
        "coverageStatus": coverage_status,
        "paginationMode": pagination_mode,
        "rawRowsEstimated": False,
    }


SINA_BIDS: Dict[str, object] = {}  # loaded from SQLite by store.py


def sina_symbol(code: str) -> str:
    if code.startswith(("5", "6", "9")):
        return "sh" + code
    if code.startswith(("4", "8")):
        return "bj" + code
    return "sz" + code


def discover_sina_bid(code: str) -> str:
    cached = SINA_BIDS.get(code)
    if cached:
        return str(cached)
    symbol = sina_symbol(code)
    page_url = f"https://guba.sina.cn/?s=bar&name={symbol}&from=redirect"
    page = request_text(page_url, "sina", attempts=1, timeout=12)
    patterns = (
        r'["\']bid["\']\s*:\s*["\']?(\d+)',
        r"\bbid\s*[:=]\s*['\"]?(\d+)",
        r"data-bid=['\"](\d+)",
    )
    for pattern in patterns:
        matched = re.search(pattern, page, re.I)
        if matched:
            SINA_BIDS[code] = matched.group(1)
            return matched.group(1)
    raise RuntimeError(f"新浪股吧未找到 {code} 的公开论坛编号")


def truthy(value: object) -> bool:
    return value is True or str(value or "").strip().lower() in {"1", "true", "yes"}


def fetch_sina(spec: Mapping[str, object]) -> Dict[str, object]:
    code = str(spec["code"])
    stock_name = str(spec["name"])
    label = f"{stock_name}新浪股吧"
    source_key = str(spec["key"])
    symbol = sina_symbol(code)
    page_url = f"https://guba.sina.cn/?s=bar&name={symbol}&from=redirect"
    bid = discover_sina_bid(code)
    all_rows: List[Dict[str, object]] = []
    raw_times: List[datetime] = []
    raw_rows = 0
    page_count = 0
    cap_hit: bool | None = False
    coverage_status = "unknown"
    target_reached = False
    cursor_value = ""
    cursor_tid = ""
    seen_cursors: set[Tuple[str, str]] = set()
    api_url = ""

    for page_number in range(1, COLLECTOR_PAGE_LIMIT + 1):
        query: Dict[str, object] = {"s": "h5bar", "bid": bid, "num": SINA_PAGE_SIZE}
        if cursor_value and cursor_tid:
            query["relate_value"] = cursor_value
            query["relate_tid"] = cursor_tid
        api_url = "https://guba.sina.cn/api/?" + urllib.parse.urlencode(query)
        payload = request_json(api_url, "sina", attempts=2, timeout=12)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        rows = data.get("threads") if isinstance(data, dict) else []
        if not isinstance(rows, list):
            raise RuntimeError(f"{label} 返回结构异常")

        page_count += 1
        raw_rows += len(rows)
        page_times: List[datetime] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            all_rows.append(row)
            observed = parse_time(row.get("timestamp") or row.get("lastctime") or row.get("ctime"))
            if observed is not None:
                raw_times.append(observed)
                page_times.append(observed)

        reached_target = page_reaches_third_scoring_day(page_times)
        if reached_target:
            target_reached = True
            coverage_status = "third_trading_day_reached"
            break
        if len(rows) < SINA_PAGE_SIZE or not rows:
            coverage_status = "source_exhausted_before_third_trading_day"
            break

        last_row = rows[-1] if isinstance(rows[-1], dict) else {}
        next_value = str(last_row.get("timestamp") or "")
        next_tid = str(last_row.get("tid") or "")
        next_cursor = (next_value, next_tid)
        if not all(next_cursor) or next_cursor in seen_cursors or next_cursor == (cursor_value, cursor_tid):
            cap_hit = None
            coverage_status = "cursor_stalled_before_third_trading_day"
            break
        seen_cursors.add(next_cursor)
        cursor_value, cursor_tid = next_cursor
        if page_number == COLLECTOR_PAGE_LIMIT:
            cap_hit = True
            coverage_status = "page_cap_reached_before_third_trading_day"

    posts: List[Dict[str, object]] = []
    author_day_counts: Dict[Tuple[str, str], int] = defaultdict(int)
    seen_ids: set[str] = set()
    for row in all_rows:
        user = row.get("user") if isinstance(row.get("user"), dict) else {}
        if truthy(user.get("verified")):
            continue
        nickname = str(user.get("nick") or user.get("name") or "")
        if any(word in nickname for word in AUTHOR_BLOCK_WORDS):
            continue
        user_key = str(user.get("uid") or nickname or row.get("tid") or "unknown")
        text = clean_text(row.get("title") or row.get("content") or row.get("long_content"))
        published = parse_time(row.get("timestamp") or row.get("lastctime") or row.get("ctime"))
        if not valid_text(text) or published is None:
            continue
        post_id = str(row.get("tid") or normalize_text(text))
        if post_id in seen_ids:
            continue
        seen_ids.add(post_id)
        if not author_daily_admit(author_day_counts, user_key, published):
            continue
        posts.append(make_post(
            post_id=post_id,
            text=text,
            published=published,
            comments=row.get("reply"),
            clicks=row.get("views"),
            likes=row.get("like"),
            source_key=source_key,
            source_code=code,
            source_name=label,
            platform="sina",
            author_key=user_key,
        ))
    return {
        "key": source_key,
        "code": code,
        "name": label,
        "platform": "sina",
        "url": page_url,
        "posts": posts,
        "fetchedAt": common.NOW.isoformat(),
        "fresh": True,
        **collection_metadata(
            raw_times=raw_times,
            posts=posts,
            raw_rows=raw_rows,
            page_count=page_count,
            cap_hit=cap_hit,
            chronological=True,
            fresh_fetched_now=True,
            fetched_at=common.NOW,
            third_day_reached=target_reached,
        ),
        "coverageStatus": coverage_status,
        "paginationMode": "cursor",
        "rawRowsEstimated": False,
    }


THS_CONFIG: Dict[str, object] = {}  # loaded from SQLite by store.py


def ths_market_fallback(code: str) -> int:
    if code == "1A0001":
        return 16
    return 17 if code.startswith(("5", "6", "9")) else 33


def ths_get_json(path_and_query: str) -> Dict[str, object]:
    # 只读取同花顺公开社区端点，不传账号、Cookie 或个人参数。
    # 该站在 Windows 无人值守环境中的 HTTPS 经常先挂起再断开，而同一
    # 公开 JSON 的 HTTP 入口实测稳定；优先稳定入口可把整轮35个板块源
    # 从几十分钟降到数分钟。失败时仍回退 HTTPS。
    global THS_API_BASE
    if THS_API_BASE:
        try:
            return request_json(THS_API_BASE + path_and_query, "ths", attempts=1, timeout=8)
        except RuntimeError:
            THS_API_BASE = None
    last_error: RuntimeError | None = None
    for base in ("http://c.10jqka.com.cn", "https://c.10jqka.com.cn"):
        try:
            payload = request_json(base + path_and_query, "ths", attempts=1, timeout=8)
            THS_API_BASE = base
            return payload
        except RuntimeError as exc:
            last_error = exc
    raise last_error or RuntimeError("同花顺公开社区端点不可用")


def ths_cached_config(cache_key: str) -> Dict[str, object] | None:
    value = THS_CONFIG.get(cache_key)
    if not isinstance(value, dict):
        return None
    discovered = parse_time(value.get("discoveredAt"))
    if discovered is None or common.NOW - discovered > timedelta(days=7):
        return None
    return dict(value)


def discover_ths_forum(spec: Mapping[str, object]) -> Dict[str, object]:
    cache_key = str(spec["key"])
    cached = ths_cached_config(cache_key)
    if cached:
        return cached
    forum_code = str(spec["code"])
    market_id = safe_int(spec.get("marketId"), ths_market_fallback(forum_code))
    forum_name = str(spec.get("name") or forum_code)
    related_scenes: List[Dict[str, object]] = []
    discovery_status = "direct_only"
    if bool(spec.get("preferScene", True)):
        query = urllib.parse.urlencode({
            "code": forum_code,
            "marketId": market_id,
            "source": "stock",
        })
        try:
            payload = ths_get_json("/lgt/cache/open/api/forum/v2/index?" + query)
            data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
            configs = (
                data.get("function_configs")
                if isinstance(data.get("function_configs"), Mapping) else {}
            )
            raw_scenes = configs.get("related_scenes") if isinstance(configs, Mapping) else []
            for scene in raw_scenes if isinstance(raw_scenes, list) else []:
                if not isinstance(scene, Mapping):
                    continue
                scene_code = str(scene.get("scene_code") or "").strip()
                scene_market = safe_int(scene.get("scene_market"), 0)
                if not scene_code or not scene_market:
                    continue
                related_scenes.append({
                    "forumCode": scene_code,
                    "marketId": scene_market,
                    "forumName": str(scene.get("scene_name") or scene_code),
                    "talkCount": max(0, safe_int(scene.get("talk_num"))),
                })
            discovery_status = "metadata_with_related_scenes"
        except RuntimeError:
            # 关联社区是增强项；概念社区本身仍可独立读取。
            discovery_status = "metadata_unavailable_direct_fallback"
    result = {
        "forumCode": forum_code,
        "marketId": market_id,
        "forumName": forum_name,
        "relatedScenes": related_scenes,
        "discoveryStatus": discovery_status,
        "discoveredAt": common.NOW.isoformat(),
        "directFallback": not bool(related_scenes),
    }
    THS_CONFIG[cache_key] = result
    return result


def fetch_ths_hot_pages(
    forum_code: str,
    market_id: int,
) -> Tuple[List[Dict[str, object]], int, bool, str]:
    """Read a bounded ranked feed using THS' public last_score cursor."""

    collected: List[Dict[str, object]] = []
    seen: set[str] = set()
    last_score: object = None
    page_count = 0
    has_more = False
    first_path = ""
    for _ in range(THS_CURSOR_PAGE_LIMIT):
        params: Dict[str, object] = {
            "code": forum_code,
            "market_id": market_id,
            "page": 1,
            "page_size": 15,
        }
        if last_score not in (None, ""):
            params["last_score"] = last_score
        path = "/lgt/post/open/api/forum/content/v1/hot_feed?" + urllib.parse.urlencode(params)
        if not first_path:
            first_path = path
        payload = ths_get_json(path)
        if safe_int(payload.get("status_code"), -1) != 0:
            raise RuntimeError(str(payload.get("status_msg") or "同花顺社区读取失败"))
        data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
        rows = data.get("feed") if isinstance(data.get("feed"), list) else []
        page_count += 1
        added = 0
        for row in rows:
            if not isinstance(row, dict):
                continue
            info = row.get("info") if isinstance(row.get("info"), Mapping) else {}
            identity = str(info.get("id") or hashlib.sha256(
                json.dumps(row, ensure_ascii=False, sort_keys=True).encode("utf-8")
            ).hexdigest())
            if identity in seen:
                continue
            seen.add(identity)
            collected.append(row)
            added += 1
        has_more = bool(data.get("has_more"))
        next_score = data.get("last_score")
        if not rows or not has_more or not added or next_score in (None, "", last_score):
            break
        last_score = next_score
        time.sleep(0.8)
    return collected, page_count, has_more, first_path


def fetch_ths(spec: Mapping[str, object]) -> Dict[str, object]:
    # 同花顺公开端点低频读取；概念与其关联场景最终仍只形成一个来源单位。
    time.sleep(0.5)
    config = discover_ths_forum(spec)
    forum_code = str(config["forumCode"])
    forum_name = str(config.get("forumName") or spec.get("name") or forum_code)
    label = f"同花顺{forum_name}"
    source_key = str(spec["key"])
    entries = [{
        "forumCode": forum_code,
        "marketId": safe_int(config["marketId"]),
        "forumName": forum_name,
        "layer": "concept",
    }]
    for scene in config.get("relatedScenes", []):
        if isinstance(scene, Mapping):
            entries.append({**dict(scene), "layer": "related_scene"})

    feed_rows: List[Tuple[Dict[str, object], Mapping[str, object]]] = []
    page_count = 0
    cursor_has_more = False
    first_path = ""
    for entry in entries:
        rows, pages, has_more, path = fetch_ths_hot_pages(
            str(entry["forumCode"]), safe_int(entry["marketId"])
        )
        page_count += pages
        cursor_has_more = cursor_has_more or has_more
        if not first_path:
            first_path = path
        feed_rows.extend((row, entry) for row in rows)
        if entry is not entries[-1]:
            time.sleep(0.8)
    api_url = "https://c.10jqka.com.cn" + first_path

    posts: List[Dict[str, object]] = []
    author_day_counts: Dict[Tuple[str, str], int] = defaultdict(int)
    seen_ids: set[str] = set()
    raw_times: List[datetime] = []
    ordinary_post_count = 0
    ordinary_comment_count = 0
    related_scene_post_count = 0
    for row, entry in feed_rows:
        if not isinstance(row, dict):
            continue
        info = row.get("info") if isinstance(row.get("info"), dict) else {}
        author = row.get("author") if isinstance(row.get("author"), dict) else {}
        stat = row.get("stat") if isinstance(row.get("stat"), dict) else {}
        published = parse_time(info.get("ctime"))
        if published is None:
            continue
        raw_times.append(published)
        post_id = str(info.get("id") or "")
        author_name = str(author.get("name") or "")
        author_key = str(author.get("id") or author_name or post_id)
        is_ordinary_post = (
            str(info.get("state") or "") == "passAudit"
            and str(info.get("type") or "") == "post"
            and safe_int(info.get("community_biz_type"), -1) == 1
            and not author.get("identity_tag")
            and not author.get("medals")
            and not author.get("medal")
            and not any(word in author_name for word in AUTHOR_BLOCK_WORDS)
            and not row.get("forward")
        )
        if is_ordinary_post and post_id not in seen_ids:
            def full_nested(value: object) -> str:
                return clean_text(value.get("content"), max_chars=2000) if isinstance(value, Mapping) else clean_text(value, max_chars=2000)
            full_text = " ".join(filter(None, (full_nested(row.get("title")), full_nested(row.get("abstract")))))
            text = clean_text(full_text)
            if valid_text(text) and author_daily_admit(author_day_counts, author_key, published, limit=1):
                seen_ids.add(post_id)
                post = make_post(
                    post_id=post_id or normalize_text(text),
                    text=text,
                    published=published,
                    comments=stat.get("comment_num"),
                    clicks=stat.get("forward_num"),
                    likes=stat.get("like_num"),
                    source_key=source_key,
                    source_code=forum_code,
                    source_name=label,
                    platform="ths",
                    author_key=author_key,
                )
                post.update({
                    "originalLength": len(normalize_text(full_text)),
                    "stockTagCount": sum(
                        1 for tag in row.get("tags", [])
                        if isinstance(tag, Mapping) and str(tag.get("type") or "").lower() == "stock"
                    ) if isinstance(row.get("tags"), list) else 0,
                    "communityLayer": entry.get("layer"),
                    "communityName": entry.get("forumName"),
                    "certified": False,
                })
                posts.append(post)
                ordinary_post_count += 1
                if entry.get("layer") == "related_scene":
                    related_scene_post_count += 1

        comment_block = row.get("comment") if isinstance(row.get("comment"), dict) else {}
        comments = comment_block.get("comments") if isinstance(comment_block.get("comments"), list) else []
        for index, comment in enumerate(comments):
            if not isinstance(comment, dict) or str(comment.get("tag") or "") != "ordinary":
                continue
            nickname = str(comment.get("nickname") or "")
            if any(word in nickname for word in AUTHOR_BLOCK_WORDS):
                continue
            user_key = str(comment.get("uid") or nickname or f"{post_id}:{index}")
            text = clean_text(comment.get("content"), max_chars=180)
            if not valid_text(text):
                continue
            comment_published = parse_time(
                comment.get("ctime")
                or comment.get("create_time")
                or comment.get("timestamp")
                or comment.get("publish_time")
            )
            time_inherited = comment_published is None
            if comment_published is None:
                comment_published = published
            else:
                raw_times.append(comment_published)
            if not author_daily_admit(author_day_counts, user_key, comment_published, limit=1):
                continue
            comment_id = str(comment.get("id") or f"{post_id}:comment:{index}")
            if comment_id in seen_ids:
                continue
            seen_ids.add(comment_id)
            post = make_post(
                post_id=comment_id,
                text=text,
                published=comment_published,
                comments=0,
                clicks=0,
                likes=0,
                source_key=source_key,
                source_code=forum_code,
                source_name=label,
                platform="ths",
                author_key=user_key,
                kind="comment",
                time_inherited=time_inherited,
                parent_post_id=post_id,
            )
            post.update({
                "originalLength": len(normalize_text(text)),
                "stockTagCount": 0,
                "communityLayer": entry.get("layer"),
                "communityName": entry.get("forumName"),
                "certified": False,
            })
            posts.append(post)
            ordinary_comment_count += 1
    if not feed_rows:
        raise RuntimeError(f"{label} 公开热门流为空")
    return {
        "key": source_key,
        "code": forum_code,
        "name": label,
        "platform": "ths",
        "url": api_url,
        "posts": posts,
        "fetchedAt": common.NOW.isoformat(),
        "fresh": True,
        **collection_metadata(
            raw_times=raw_times,
            posts=posts,
            raw_rows=len(feed_rows),
            page_count=page_count,
            cap_hit=cursor_has_more,
            chronological=False,
            fresh_fetched_now=True,
            fetched_at=common.NOW,
        ),
        "coverageStatus": "non_chronological_hot_feed",
        "paginationMode": "last_score_cursor_bounded",
        "feedType": "concept_plus_related_scene_hot_feed",
        "rawRowsEstimated": False,
        "hotFeedCensored": True,
        "ordinaryPostCount": ordinary_post_count,
        "ordinaryCommentCount": ordinary_comment_count,
        "relatedScenePostCount": related_scene_post_count,
        "relatedScenes": [
            {
                "code": entry.get("forumCode"),
                "marketId": entry.get("marketId"),
                "name": entry.get("forumName"),
                "layer": entry.get("layer"),
            }
            for entry in entries
        ],
        "attentionEligible": False,
        "discoveryStatus": config.get("discoveryStatus"),
    }


def fetch_taoguba(spec: Mapping[str, object]) -> Dict[str, object]:
    """Read the anonymous latest-discussion block embedded in a Taoguba quote page.

    The public page exposes 20 newest rows.  Its genuine continuation endpoint
    requires login, so the collector explicitly marks the result as censored
    instead of claiming complete three-day volume.  Daily cache accumulation
    extends the rolling evidence without bypassing that access boundary.
    """

    code = str(spec["code"])
    prefix = "sh" if code.startswith(("5", "6", "9")) else "sz"
    full_code = prefix + code
    source_key = str(spec["key"])
    source_name = f"淘股吧{spec.get('name') or code}讨论"
    url = f"https://www.tgb.cn/quotes/{full_code}"
    page = request_text(url, "taoguba", attempts=2, timeout=12)
    matched = re.search(
        r"var\s+coolAttr\s*=\s*(\[.*?\]);\s*var\s+tempFeedID",
        page,
        re.DOTALL,
    )
    if not matched:
        # Retain a slightly looser fallback for harmless front-end whitespace/
        # variable-order changes, but never scrape rendered prose heuristically.
        matched = re.search(r"var\s+coolAttr\s*=\s*(\[.*?\])\s*;", page, re.DOTALL)
    if not matched:
        raise RuntimeError(f"{source_name} 页面没有公开最新讨论数据")
    try:
        raw_value = json.loads(matched.group(1))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{source_name} 最新讨论结构异常") from exc
    rows = raw_value if isinstance(raw_value, list) else []
    if not rows:
        raise RuntimeError(f"{source_name} 公开最新讨论为空")

    posts: List[Dict[str, object]] = []
    raw_times: List[datetime] = []
    seen_ids: set[str] = set()
    author_day_counts: Dict[Tuple[str, str], int] = defaultdict(int)
    excluded_certified = 0
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        published = parse_time(row.get("actionDate"))
        if published is None:
            continue
        raw_times.append(published)
        user_title = row.get("userTitle") if isinstance(row.get("userTitle"), Mapping) else {}
        if safe_int(row.get("auth"), 0) > 0 or str(user_title.get("title") or "").strip():
            excluded_certified += 1
            continue
        if str(row.get("deleteFlag") or "N").upper() not in {"", "N", "0", "FALSE"}:
            continue
        author_name = clean_text(row.get("userName"), max_chars=60)
        if any(word in author_name for word in AUTHOR_BLOCK_WORDS):
            excluded_certified += 1
            continue
        post_id = str(row.get("rID") or row.get("riD") or row.get("newTopicID") or "")
        if not post_id or post_id in seen_ids:
            continue
        raw_subject = str(row.get("subject") or "")
        raw_body = str(row.get("body") or "")
        raw_html = " ".join(filter(None, (raw_subject, raw_body)))
        kind = "reply" if str(row.get("rType") or row.get("rtype") or "").upper() == "R" else "post"
        text = clean_text(raw_body if kind == "reply" else raw_html)
        if not valid_text(text):
            continue
        author_key = str(row.get("userID") or author_name or post_id)
        if not author_daily_admit(author_day_counts, author_key, published, limit=2):
            continue
        seen_ids.add(post_id)
        post = make_post(
            post_id=post_id,
            text=text,
            published=published,
            comments=row.get("replyNum"),
            clicks=row.get("viewNum"),
            likes=row.get("usefulNum"),
            source_key=source_key,
            source_code=code,
            source_name=source_name,
            platform="taoguba",
            author_key=author_key,
            kind=kind,
        )
        post.update({
            "originalLength": len(normalize_text(clean_text(raw_html, max_chars=4000))),
            "stockTagCount": len(re.findall(
                r"<font[^>]*color\s*=\s*['\"]?#?4793F1", raw_html, re.I
            )),
            "certified": False,
            "anonymousPublicInitialPage": True,
        })
        posts.append(post)

    third_reached = reached_third_scoring_day(raw_times)
    return {
        "key": source_key,
        "code": code,
        "name": source_name,
        "platform": "taoguba",
        "url": url,
        "posts": posts,
        "fetchedAt": common.NOW.isoformat(),
        "fresh": True,
        **collection_metadata(
            raw_times=raw_times,
            posts=posts,
            raw_rows=len(rows),
            page_count=1,
            cap_hit=len(rows) >= TAOGUBA_PAGE_SIZE,
            chronological=True,
            fresh_fetched_now=True,
            fetched_at=common.NOW,
            third_day_reached=third_reached,
        ),
        "coverageStatus": "third_day_reached" if third_reached else "anonymous_page_cap_lower_bound",
        "paginationMode": "anonymous_initial_page_only",
        "feedType": "latest_stock_discussion",
        "rawRowsEstimated": False,
        "volumeIsLowerBound": True,
        "excludedCertifiedCount": excluded_certified,
        "attentionEligible": True,
    }


def build_source_specs() -> Tuple[Dict[str, Dict[str, object]], List[str], Dict[str, List[str]]]:
    """生成每日采集计划。

    东方财富、新浪、淘股吧分别读取三家代表公司的个股社区；同花顺读取
    明确配置的板块社区及其公开关联场景。入口数只增加证据覆盖，正式聚合
    仍由四个固定25%渠道席位控制。
    """

    def stock_pairs(value: object) -> List[Tuple[str, str]]:
        rows: List[Tuple[str, str]] = []
        if isinstance(value, Mapping):
            value = [value]
        elif (
            isinstance(value, (list, tuple))
            and len(value) >= 2
            and not isinstance(value[0], (list, tuple, Mapping))
        ):
            value = [value]
        if not isinstance(value, (list, tuple)):
            return rows
        for item in value:
            if isinstance(item, Mapping):
                code = str(item.get("code") or "").strip()
                name = str(item.get("name") or code).strip()
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                code = str(item[0]).strip()
                name = str(item[1]).strip()
            else:
                continue
            if code:
                rows.append((code, name or code))
        return rows

    specs: Dict[str, Dict[str, object]] = {}
    market_keys: List[str] = []
    sector_keys: Dict[str, List[str]] = {}

    for code, name in MARKET_EASTMONEY_SOURCES:
        key = f"eastmoney:{code}"
        specs[key] = {"key": key, "platform": "eastmoney", "code": code, "name": name}
        market_keys.append(key)
    ths_market_key = "ths:market:1A0001"
    specs[ths_market_key] = {
        "key": ths_market_key,
        "platform": "ths",
        "code": "1A0001",
        "name": "上证指数讨论",
        "marketId": 16,
        "preferScene": False,
    }
    market_keys.append(ths_market_key)

    for sector_key, definition in SECTORS.items():
        keys: List[str] = []
        source_stocks = stock_pairs(definition.get("sourceStocks") or definition.get("stocks"))
        if not source_stocks:
            source_stocks = stock_pairs(definition.get("representativeCompanies"))[:2]
        if not source_stocks:
            raise ValueError(f"板块 {sector_key} 没有可用的论坛采集公司")

        industry_rows = stock_pairs(definition.get("industry"))
        eastmoney_sources = [*industry_rows[:1], *source_stocks]
        for code, name in eastmoney_sources:
            key = f"eastmoney:{code}"
            specs[key] = {
                "key": key,
                "platform": "eastmoney",
                "code": code,
                "name": f"{name}吧" if not str(name).endswith("吧") else name,
            }
            if key not in keys:
                keys.append(key)

        sina_stocks = stock_pairs(definition.get("sinaStocks")) or source_stocks[:1]
        for sina_code, sina_name in sina_stocks:
            sina_key = f"sina:{sina_code}"
            specs[sina_key] = {
                "key": sina_key,
                "platform": "sina",
                "code": sina_code,
                "name": sina_name,
            }
            if sina_key not in keys:
                keys.append(sina_key)

        ths_rows = definition.get("thsCommunities")
        if not isinstance(ths_rows, list) or not ths_rows:
            raise ValueError(f"板块 {sector_key} 没有配置同花顺板块社区")
        for community in ths_rows:
            if not isinstance(community, Mapping):
                continue
            ths_code = str(community.get("code") or "").strip()
            if not ths_code:
                continue
            ths_key = f"ths:sector:{sector_key}:{ths_code}"
            specs[ths_key] = {
                "key": ths_key,
                "platform": "ths",
                "code": ths_code,
                "name": str(community.get("name") or definition["name"]),
                "marketId": safe_int(community.get("marketId"), 48),
                "preferScene": True,
                "sectorKey": sector_key,
            }
            keys.append(ths_key)

        for taoguba_code, taoguba_name in source_stocks:
            taoguba_key = f"taoguba:{taoguba_code}"
            specs[taoguba_key] = {
                "key": taoguba_key,
                "platform": "taoguba",
                "code": taoguba_code,
                "name": taoguba_name,
                "sectorKey": sector_key,
            }
            if taoguba_key not in keys:
                keys.append(taoguba_key)
        sector_keys[sector_key] = keys
    return specs, market_keys, sector_keys


def fetch_source(spec: Mapping[str, object]) -> Dict[str, object]:
    platform = str(spec["platform"])
    if platform == "eastmoney":
        return fetch_eastmoney(spec)
    if platform == "sina":
        return fetch_sina(spec)
    if platform == "ths":
        return fetch_ths(spec)
    if platform == "taoguba":
        return fetch_taoguba(spec)
    raise RuntimeError(f"未知平台：{platform}")


def cache_is_usable(source: Mapping[str, object]) -> bool:
    fetched = parse_time(source.get("fetchedAt"))
    if fetched is None or common.NOW - fetched > timedelta(hours=72):
        return False
    return bool(source.get("posts"))


def cache_is_recent(source: Mapping[str, object], minutes: int = 45) -> bool:
    fetched = parse_time(source.get("fetchedAt"))
    return bool(source.get("posts")) and fetched is not None and common.NOW - fetched <= timedelta(minutes=minutes)


def accumulate_taoguba_snapshots(
    fresh: Dict[str, object],
    previous: Mapping[str, object] | None,
) -> Dict[str, object]:
    """Accumulate anonymous 20-row snapshots without claiming uncensored volume."""

    if str(fresh.get("platform") or "") != "taoguba" or not isinstance(previous, Mapping):
        return fresh
    combined: Dict[str, Dict[str, object]] = {}
    cutoff = common.NOW - timedelta(days=10)
    for source in (previous, fresh):
        for raw in source.get("posts", []):
            if not isinstance(raw, Mapping):
                continue
            post = dict(raw)
            published = post.get("published") if isinstance(post.get("published"), datetime) else parse_time(post.get("publishTime"))
            if published is None or published < cutoff:
                continue
            post["published"] = published
            identity = str(post.get("id") or hashlib.sha256(
                normalize_text(str(post.get("title") or "")).encode("utf-8")
            ).hexdigest())
            combined[identity] = post
    merged = sorted(combined.values(), key=lambda post: post["published"], reverse=True)
    return {
        **fresh,
        "posts": merged,
        "snapshotAccumulated": True,
        "snapshotAccumulatedPostCount": len(merged),
        "volumeIsLowerBound": True,
    }




def restore_forum_cache(raw: object) -> Dict[str, Dict[str, object]]:
    """原 load_forum_cache 的还原逻辑，输入改为 store 从 SQLite 读出的 dict。"""
    if not isinstance(raw, dict):
        return {}
    restored: Dict[str, Dict[str, object]] = {}
    for old_key, source in raw.items():
        if not isinstance(source, dict):
            continue
        platform = str(source.get("platform") or "eastmoney")
        key = str(source.get("key") or old_key)
        if ":" not in key:
            key = f"{platform}:{key}"
        posts: List[Dict[str, object]] = []
        for item in source.get("posts", []):
            if not isinstance(item, dict):
                continue
            published = parse_time(item.get("publishTime"))
            if published is None:
                continue
            posts.append({
                **item,
                "published": published,
                "platform": str(item.get("platform") or platform),
                "platformName": str(item.get("platformName") or PLATFORM_NAMES.get(platform, platform)),
                "sourceKey": str(item.get("sourceKey") or key),
                "kind": str(item.get("kind") or "post"),
                "timeInherited": bool(
                    item.get("timeInherited")
                    if "timeInherited" in item
                    else platform == "ths" and str(item.get("kind") or "post") == "comment"
                ),
            })
        metadata = collection_metadata(
            raw_times=[],
            posts=posts,
            raw_rows=safe_int(source.get("rawRows"), len(posts)),
            page_count=safe_int(source.get("pageCount"), 1 if posts else 0),
            cap_hit=source.get("capHit") if "capHit" in source else None,
            chronological=(
                bool(source.get("chronological"))
                if "chronological" in source
                else platform in {"eastmoney", "sina", "taoguba"}
            ),
            fresh_fetched_now=False,
            fetched_at=source.get("fetchedAt"),
        )
        for field in (
            "rawRows", "pageCount", "oldestSeen", "newestSeen", "capHit",
            "chronological", "coverageDays", "thirdTradingDayReached",
        ):
            if field in source:
                metadata[field] = source[field]
        metadata["freshFetchedNow"] = False
        metadata["rawRowsEstimated"] = bool(source.get("rawRowsEstimated", "rawRows" not in source))
        restored[key] = {
            **source,
            **metadata,
            "coverageStatus": str(source.get("coverageStatus") or "legacy_cache_unknown"),
            "key": key,
            "platform": platform,
            "posts": posts,
        }
    return restored


def serialize_forum_cache(results: Mapping[str, Dict[str, object]]) -> Dict[str, Dict[str, object]]:
    """原 save_forum_cache 的序列化逻辑，返回 dict 交 store 写 SQLite。"""
    serializable: Dict[str, Dict[str, object]] = {}
    for key, source in results.items():
        posts = [{field: value for field, value in item.items() if field != "published"} for item in source.get("posts", [])]
        serializable[key] = {**source, "posts": posts}
    return serializable
