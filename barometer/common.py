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
"""晴雨表文本工具/过滤器与采集元数据（原 update_index.py 工具段）。

NOW 是可变模块状态：原脚本每次进程启动取一次当前时间；集成进 fund
长驻进程后由 pipeline.build_snapshot 在每轮运行开始时刷新 common.NOW，
其余逻辑与原脚本一致。
"""

from __future__ import annotations

import html
import re
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Mapping, Sequence, Tuple

from .lexicon import *  # noqa: F401,F403 (ported constants/lexicon)
from .trading_calendar import (
    is_trading_day,
    latest_trading_day,
    previous_trading_days,
)

NOW = datetime.now(CN_TZ)


def now_cn() -> datetime:
    return datetime.now(CN_TZ)


def set_now(value: datetime) -> datetime:
    global NOW
    NOW = value
    return NOW


def clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def round1(value: float) -> float:
    return round(clamp(value), 1)


def safe_int(value: object, default: int = 0) -> int:
    try:
        raw = default if value is None or str(value).strip() == "" else value
        return int(float(str(raw)))
    except (TypeError, ValueError):
        return default


def clean_text(value: object, max_chars: int = 260) -> str:
    text = html.unescape(str(value or ""))
    text = re.sub(r"<hx_stock[^>]*>\s*stockName:([^,<]+).*?</hx_stock>", r" \1 ", text, flags=re.I | re.S)
    text = re.sub(r"<hx_at[^>]*>.*?</hx_at>", " ", text, flags=re.I | re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"[\u200b\ufeff]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_chars].rstrip()


def nested_content(value: object) -> str:
    if isinstance(value, dict):
        return clean_text(value.get("content"))
    return clean_text(value)


def normalize_text(text: str) -> str:
    return re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "", text).lower()


def valid_text(text: str) -> bool:
    compact = normalize_text(text)
    if len(compact) < 4 or compact in LOW_INFORMATION:
        return False
    if any(word in text for word in SPAM_WORDS):
        return False
    marketing_hits = sum(1 for word in MARKETING_WORDS if word in text)
    # 只拦“长文本 + 多个营销线索/明确号召”的组合，不因篇幅删除正常讨论。
    if len(compact) >= 30 and marketing_hits >= 2 and any(word in text for word in MARKETING_CALLS):
        return False
    return True


def grassroots_style_weight(post: Mapping[str, object]) -> float:
    """Estimate ordinary-user expression without guessing anyone's identity or IQ.

    The rule is deliberately symmetric: it changes how much evidence a piece of
    text supplies, never whether bullish or bearish language is preferred.
    Certified/official material is excluded by collectors; this second layer
    reduces the remaining long-form research/self-media style and gives ordinary
    comments, position questions and colloquial first-person language full weight.
    """

    if bool(post.get("certified")):
        return 0.0
    text = str(post.get("title") or "")
    compact_length = max(
        len(normalize_text(text)),
        safe_int(post.get("originalLength")),
    )
    kind = str(post.get("kind") or "post")
    if kind in {"comment", "reply"}:
        weight = 1.0
    elif compact_length <= 240:
        weight = 1.0
    elif compact_length <= 600:
        weight = 0.45
    else:
        weight = 0.10

    stock_tags = max(0, safe_int(post.get("stockTagCount")))
    if stock_tags >= 3:
        weight *= 0.35
    elif stock_tags == 2:
        weight *= 0.70

    professional_hits = len(PROFESSIONAL_STYLE_RE.findall(text))
    if professional_hits:
        weight *= max(0.20, 1.0 - 0.30 * professional_hits)
    if GRASSROOTS_VOICE_RE.search(text) or re.search(r"[?？]", text):
        weight *= 1.15
    return round(max(0.0, min(1.0, weight)), 4)


def parse_time(value: object) -> datetime | None:
    if isinstance(value, (int, float)) or str(value or "").strip().isdigit():
        number = float(value or 0)
        if number > 10_000_000_000:
            number /= 1000.0
        try:
            return datetime.fromtimestamp(number, timezone.utc).astimezone(CN_TZ)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
        return parsed.replace(tzinfo=CN_TZ) if parsed.tzinfo is None else parsed.astimezone(CN_TZ)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=CN_TZ)
        except ValueError:
            continue
    return None


def make_post(
    *,
    post_id: object,
    text: str,
    published: datetime,
    comments: object,
    clicks: object,
    likes: object,
    source_key: str,
    source_code: str,
    source_name: str,
    platform: str,
    author_key: object = "",
    kind: str = "post",
    time_inherited: bool = False,
    parent_post_id: object = "",
) -> Dict[str, object]:
    post = {
        "id": f"{platform}:{post_id}",
        "title": text,
        "published": published,
        "publishTime": published.isoformat(),
        "comments": max(0, safe_int(comments)),
        "clicks": max(0, safe_int(clicks)),
        "likes": max(0, safe_int(likes)),
        "sourceKey": source_key,
        "sourceCode": source_code,
        "source": source_name,
        "platform": platform,
        "platformName": PLATFORM_NAMES[platform],
        "authorKey": str(author_key or ""),
        "kind": kind,
        "timeInherited": bool(time_inherited),
    }
    if parent_post_id:
        post["parentPostId"] = str(parent_post_id)
    return post


def author_daily_admit(
    counts: Dict[Tuple[str, str], int],
    author_key: object,
    published: datetime,
    *,
    limit: int = AUTHOR_DAILY_LIMIT,
) -> bool:
    """Apply the collection cap to an author *and publication date*.

    Applying the cap to a whole page made an active author consume the quota on
    the newest day and silently removed their observations from the preceding
    two scoring days.  The scoring layer already uses the same author/day unit,
    so the collector now preserves that unit as well.
    """

    local = published.replace(tzinfo=CN_TZ) if published.tzinfo is None else published.astimezone(CN_TZ)
    bucket = (str(author_key or "unknown"), local.date().isoformat())
    if counts[bucket] >= max(1, int(limit)):
        return False
    counts[bucket] += 1
    return True


def scoring_market_day(as_of: datetime | None = None) -> date:
    """Return the A-share session that owns a scoring snapshot.

    A weekend or exchange holiday update belongs to the latest completed
    trading date.  On a trading day, an update before 15:10 is also assigned
    to the previous completed session: otherwise a partial morning/afternoon
    post count would receive the same 50% weight as a full trading day.
    ``updatedAt`` still records the real collection time; this helper only
    controls the scoring window and the history-point date.
    """

    as_of = as_of or NOW
    local = as_of.replace(tzinfo=CN_TZ) if as_of.tzinfo is None else as_of.astimezone(CN_TZ)
    if is_trading_day(local.date()) and (local.hour, local.minute) < (15, 10):
        return latest_trading_day(local.date() - timedelta(days=1))
    return latest_trading_day(local)


def scoring_trading_days(as_of: datetime | None = None) -> List[date]:
    """Return the three scoring sessions, newest first."""

    as_of = as_of or NOW
    return previous_trading_days(scoring_market_day(as_of), TRADING_WINDOW_SIZE)


def third_scoring_day(as_of: datetime | None = None) -> date:
    """Oldest A-share session required by the 50/30/20 scoring window."""

    as_of = as_of or NOW
    days = scoring_trading_days(as_of)
    return days[-1] if days else scoring_market_day(as_of)


def reached_third_scoring_day(times: Sequence[datetime], as_of: datetime | None = None) -> bool:
    as_of = as_of or NOW
    boundary = third_scoring_day(as_of)
    return any(
        (item.replace(tzinfo=CN_TZ) if item.tzinfo is None else item.astimezone(CN_TZ)).date() <= boundary
        for item in times
    )


def page_reaches_third_scoring_day(times: Sequence[datetime], as_of: datetime | None = None) -> bool:
    """Use the chronological tail so stale pinned posts cannot stop pagination."""

    as_of = as_of or NOW
    if not times:
        return False
    boundary = third_scoring_day(as_of)
    tail = list(times[-min(10, len(times)):])
    reached = sum(
        1
        for item in tail
        if (item.replace(tzinfo=CN_TZ) if item.tzinfo is None else item.astimezone(CN_TZ)).date()
        <= boundary
    )
    return reached >= min(3, len(tail))


def collection_metadata(
    *,
    raw_times: Sequence[datetime],
    posts: Sequence[Mapping[str, object]],
    raw_rows: int,
    page_count: int,
    cap_hit: bool | None,
    chronological: bool,
    fresh_fetched_now: bool,
    fetched_at: object = None,
    third_day_reached: bool | None = None,
) -> Dict[str, object]:
    """Build explicit, cache-safe evidence about source coverage.

    ``rawRows`` describes server rows before filtering. ``coverageDays`` and
    the time bounds use raw row timestamps when available, so an excluded
    verified/spam post still proves that the pagination cursor reached a day.
    ``cacheAge`` is seconds as of this process' ``NOW`` and is never presented
    as source completeness.
    """

    observed: List[datetime] = []
    for value in raw_times:
        if isinstance(value, datetime):
            observed.append(value.replace(tzinfo=CN_TZ) if value.tzinfo is None else value.astimezone(CN_TZ))
    if not observed:
        for post in posts:
            value = post.get("published")
            if not isinstance(value, datetime):
                value = parse_time(post.get("publishTime"))
            if isinstance(value, datetime):
                observed.append(value.replace(tzinfo=CN_TZ) if value.tzinfo is None else value.astimezone(CN_TZ))

    fetched = parse_time(fetched_at) or NOW
    cache_age = max(0, int((NOW - fetched).total_seconds()))
    coverage_days = sorted({item.date().isoformat() for item in observed}, reverse=True)
    return {
        "rawRows": max(0, int(raw_rows)),
        "pageCount": max(0, int(page_count)),
        "oldestSeen": min(observed).isoformat() if observed else None,
        "newestSeen": max(observed).isoformat() if observed else None,
        "capHit": cap_hit,
        "chronological": bool(chronological),
        "coverageDays": coverage_days,
        "thirdTradingDayReached": (
            bool(third_day_reached)
            if third_day_reached is not None
            else reached_third_scoring_day(observed) if observed and chronological else False
        ),
        "freshFetchedNow": bool(fresh_fetched_now),
        "cacheAge": cache_age,
        "cacheAgeUnit": "seconds",
    }


