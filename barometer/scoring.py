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
"""晴雨表打分：样本选择/情绪词典打分/平台校准/公平聚合入口/板块聚合。

口径不变：四渠道各25%、缺失中性席位、近三交易日50/30/20、低样本向50
收缩、同花顺 hot_feed 只参与文本情绪不进声量。
"""

from __future__ import annotations

import hashlib
import math
import re
import statistics
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Dict, Iterable, List, Mapping, Sequence, Tuple

from . import common
from .lexicon import *  # noqa: F401,F403
from .common import *  # noqa: F401,F403
from .channel_fairness_model import (
    CHANNELS as FAIR_CHANNELS,
    MODEL_VERSION as FAIRNESS_MODEL_VERSION,
    aggregate_channel_fairness,
)
from .history_engine import ESTIMATED, MEASURED, normalized_weighted_average
from .sector_catalog import (
    PARENT_SECTORS,
    SECTOR_CATALOG_ID,
    SECTOR_CATALOG_VERSION,
    SECTORS,
)
from .trading_calendar import (
    calendar_mode,
    is_trading_day,
    latest_trading_day,
    previous_trading_days,
)


def merge_posts(results: Mapping[str, Dict[str, object]], source_keys: Sequence[str]) -> List[Dict[str, object]]:
    merged: Dict[str, Dict[str, object]] = {}
    normalized_seen: set[str] = set()
    for source_key in source_keys:
        for original in results.get(source_key, {}).get("posts", []):
            post = dict(original)
            normalized = normalize_text(str(post.get("title") or ""))
            platform = str(post.get("platform") or "unknown")
            # 精确归一化正文跨平台、跨来源去重；平台只保留在 id 身份键中。
            content_key = normalized
            raw_id = str(post.get("id") or "")
            identity_key = raw_id if raw_id.startswith(f"{platform}:") else f"{platform}:{raw_id}"
            if identity_key in merged or (normalized and content_key in normalized_seen):
                continue
            merged[identity_key] = post
            if normalized:
                normalized_seen.add(content_key)
    return sorted(merged.values(), key=lambda item: item["published"], reverse=True)


def stable_estimated_post_key(post: Mapping[str, object]) -> bytes:
    """与情绪标签无关的历史稳定抽样键。

    正常档案都有平台帖子 id，因此正文改写或词典变化不会改变入样结果；只有
    极少数缺 id 的兼容数据才用归一化正文作为身份兜底。
    """

    post_id = str(post.get("id") or "")
    fallback = "" if post_id else normalize_text(str(post.get("title") or ""))
    identity = "|".join((
        str(post.get("sourceKey") or "unknown"),
        post_id,
        str(post.get("publishTime") or post.get("published") or ""),
        str(post.get("authorKey") or post.get("authorHash") or ""),
        fallback,
    ))
    return hashlib.sha256(identity.encode("utf-8")).digest()


def apply_author_daily_limit(
    visible: Sequence[Dict[str, object]],
) -> Tuple[List[Dict[str, object]], int]:
    """按作者×自然日限额，防止单一高产账号制造虚假热度。"""

    ordered = sorted(
        visible,
        key=lambda item: item.get("published") or datetime.min.replace(tzinfo=CN_TZ),
        reverse=True,
    )
    author_day_counts: Dict[Tuple[str, str], int] = defaultdict(int)
    author_limited: List[Dict[str, object]] = []
    author_overflow = 0
    for post in ordered:
        published = post.get("published")
        day = published.astimezone(CN_TZ).strftime("%Y-%m-%d") if isinstance(published, datetime) else "unknown"
        author = str(post.get("authorKey") or post.get("authorHash") or post.get("id") or normalize_text(str(post.get("title") or "")))
        bucket = (author, day)
        if author_day_counts[bucket] >= AUTHOR_DAILY_LIMIT:
            author_overflow += 1
            continue
        author_day_counts[bucket] += 1
        author_limited.append(post)

    return author_limited, author_overflow


def select_analysis_sample(
    visible: Sequence[Dict[str, object]],
    record_type: str,
) -> Tuple[List[Dict[str, object]], Dict[str, object]]:
    """执行作者限额；仅 estimated 的情绪比例再做来源×日期稳定限额。

    每来源每日 8 条只用于避免历史文本量不均匀地改变情绪词比例。讨论量、
    独立作者和发帖速度始终使用作者限额后的全部可见文本，不能与情绪抽样
    共用上限，否则真正热门的板块会被硬截成和普通板块一样热。
    """

    author_limited, author_overflow = apply_author_daily_limit(visible)

    if record_type == MEASURED:
        return author_limited, {
            "mode": MEASURED,
            "postsBefore": len(visible),
            "postsAfterAuthorLimit": len(author_limited),
            "postsSelected": len(author_limited),
            "authorOverflowRemoved": author_overflow,
            "sourceDayBucketsCapped": 0,
            "capPerSourcePublishedDay": None,
        }

    by_source_day: Dict[Tuple[str, str], List[Dict[str, object]]] = defaultdict(list)
    for post in author_limited:
        published = post.get("published")
        day = published.astimezone(CN_TZ).strftime("%Y-%m-%d") if isinstance(published, datetime) else "unknown"
        by_source_day[(str(post.get("sourceKey") or "unknown"), day)].append(post)
    selected: List[Dict[str, object]] = []
    capped_buckets = 0
    for bucket_posts in by_source_day.values():
        if len(bucket_posts) > ESTIMATED_SOURCE_DAY_LIMIT:
            capped_buckets += 1
        selected.extend(sorted(bucket_posts, key=stable_estimated_post_key)[:ESTIMATED_SOURCE_DAY_LIMIT])
    selected.sort(
        key=lambda item: item.get("published") or datetime.min.replace(tzinfo=CN_TZ),
        reverse=True,
    )
    return selected, {
        "mode": ESTIMATED,
        "postsBefore": len(visible),
        "postsAfterAuthorLimit": len(author_limited),
        "postsSelected": len(selected),
        "authorOverflowRemoved": author_overflow,
        "sourceDayBucketsCapped": capped_buckets,
        "capPerSourcePublishedDay": ESTIMATED_SOURCE_DAY_LIMIT,
        "selection": "sha256(sourceKey,id,publishTime,authorKey); title only when id missing",
    }


def source_activity_metrics(
    posts: Sequence[Mapping[str, object]],
    as_of: datetime,
    record_type: str,
) -> Dict[str, object]:
    """计算三交易日加权的社区发帖量与独立参与广度。

    最新、上一、上两个交易日的原始权重固定为 50%/30%/20%。若某个
    交易日没有真实可见样本，只在其余可用日之间归一化，不把缺日当成 0，
    更不会补入中性 50。周末和休市日文本不进入数量或速度口径。
    """

    window_days = scoring_trading_days(as_of)
    window_set = set(window_days)
    ordered = sorted(
        (
            post for post in posts
            if isinstance(post.get("published"), datetime)
            and post_age_days(post, as_of) >= 0.0
            and published_trading_day(post) in window_set
        ),
        key=lambda item: item["published"],
        reverse=True,
    )
    by_day: Dict[date, List[Mapping[str, object]]] = defaultdict(list)
    for post in ordered:
        day = published_trading_day(post)
        if day is not None:
            by_day[day].append(post)

    effective_weights = normalized_trading_day_weights(as_of, by_day)
    daily_rows: List[Dict[str, object]] = []
    weighted_daily_posts = 0.0
    weighted_author_ratio = 0.0
    all_authors: set[str] = set()
    for index, day in enumerate(window_days):
        day_posts = by_day.get(day, [])
        equivalent_posts = sum(
            (0.72 if post.get("kind") == "comment" else 1.0)
            * float(post.get("grassrootsStyleWeight") or grassroots_style_weight(post))
            for post in day_posts
        )
        authors = {
            str(post.get("authorKey") or post.get("authorHash") or post.get("id") or "unknown")
            for post in day_posts
        }
        all_authors.update(authors)
        author_ratio = len(authors) / len(day_posts) if day_posts else 0.0
        effective_weight = effective_weights.get(day, 0.0)
        weighted_daily_posts += effective_weight * equivalent_posts
        weighted_author_ratio += effective_weight * author_ratio
        daily_rows.append({
            "date": day.isoformat(),
            "rawWeight": TRADING_DAY_WEIGHTS[index],
            "effectiveWeight": round(effective_weight, 6),
            "postCount": len(day_posts),
            "equivalentPosts": round(equivalent_posts, 3),
            "uniqueAuthors": len(authors),
            "uniqueAuthorRatio": round(author_ratio, 4),
            "available": bool(day_posts),
        })

    anchor_posts = by_day.get(window_days[0], []) if window_days else []
    anchor_equivalent = sum(
        (0.72 if post.get("kind") == "comment" else 1.0)
        * float(post.get("grassrootsStyleWeight") or grassroots_style_weight(post))
        for post in anchor_posts
    )
    anchor_authors = {
        str(post.get("authorKey") or post.get("authorHash") or post.get("id") or "unknown")
        for post in anchor_posts
    }
    total_window_equivalent = sum(float(row["equivalentPosts"]) for row in daily_rows)
    posting_velocity = max(0.0, weighted_daily_posts)

    return {
        # 新口径字段。
        "method": "three_trading_day_weighted_daily_posts",
        "marketDate": window_days[0].isoformat() if window_days else None,
        "tradingDays": [day.isoformat() for day in window_days],
        "dayWeights": list(TRADING_DAY_WEIGHTS),
        "availableTradingDayCount": len(effective_weights),
        "missingTradingDaysExcluded": len(window_days) - len(effective_weights),
        "effectiveDayWeights": {
            day.isoformat(): round(weight, 6) for day, weight in effective_weights.items()
        },
        "dailyPostCounts": daily_rows,
        "weightedDailyPosts3d": round(weighted_daily_posts, 3),
        "totalEquivalentPosts3d": round(total_window_equivalent, 3),
        "uniqueAuthors3d": len(all_authors),
        "uniqueAuthorRatio3d": round(weighted_author_ratio, 4),
        "calendarMode": calendar_mode(window_days[0]) if window_days else calendar_mode(as_of),
        # 兼容既有页面和板块热度模型的旧字段；数值已切换到三交易日口径。
        "recent24Equivalent": round(anchor_equivalent, 3),
        "effective7Equivalent": round(total_window_equivalent, 3),
        "dailyEquivalent": round(weighted_daily_posts, 3),
        "uniqueAuthors24": len(anchor_authors),
        "uniqueAuthorRatio24": round(weighted_author_ratio, 4),
        "postingVelocity": round(posting_velocity, 3),
        "logPostingVelocity": round(math.log1p(posting_velocity), 6),
        "spanRate": None,
        "spanHours": None,
        "spanSamplePosts": 0,
        "lowerBound": False,
        "usesInteractions": False,
        "usesMarketPrice": False,
    }


def estimated_attention_score(
    posts: Sequence[Mapping[str, object]],
    as_of: datetime,
) -> Tuple[float, Dict[str, object]]:
    """Compatibility helper for three-trading-day retrospective attention."""

    metrics = source_activity_metrics(posts, as_of, ESTIMATED)
    daily_equivalent = float(metrics["weightedDailyPosts3d"])
    activity = round1(
        50.0 + 30.0 * math.tanh(math.log((daily_equivalent + 2.0) / 10.0) / 1.3)
    )
    return activity, {
        "method": "three_trading_day_weighted_post_volume",
        "status": "applied" if metrics["availableTradingDayCount"] else "unavailable",
        "reason": None if metrics["availableTradingDayCount"] else "no_available_trading_day_samples",
        "dailyEquivalent": round(daily_equivalent, 3),
        "weightedDailyPosts3d": round(daily_equivalent, 3),
        "tradingDays": metrics["tradingDays"],
        "effectiveDayWeights": metrics["effectiveDayWeights"],
        "missingDaysAssumedZero": False,
        "usesFutureDates": False,
    }


def classify_persona_evidence(text: str) -> Tuple[str | None, str | None, str]:
    """互斥识别行为语料，并返回遮住分群词后的评分文本。"""

    cleaned = str(text or "").strip()
    label: str | None = None
    reason: str | None = None
    patterns: Tuple[re.Pattern[str], ...] = ()
    if HOUSEHOLD_EXPLICIT_RE.search(cleaned):
        label, reason = "baoma", "explicit_household"
        patterns = (HOUSEHOLD_EXPLICIT_RE, HOUSEHOLD_CAUTIOUS_RE)
    elif HOUSEHOLD_CAUTIOUS_RE.search(cleaned):
        label, reason = "baoma", "cautious_household_style"
        patterns = (HOUSEHOLD_EXPLICIT_RE, HOUSEHOLD_CAUTIOUS_RE)
    elif NOVICE_EVIDENCE_RE.search(cleaned) or (
        re.search(r"[?？]", cleaned) and NOVICE_MARKET_CONTEXT_RE.search(cleaned)
    ):
        label = "novice"
        reason = "explicit_question_or_learning" if NOVICE_EVIDENCE_RE.search(cleaned) else "market_question"
        patterns = (NOVICE_EVIDENCE_RE,)
    elif RETAIL_ACTION_RE.search(cleaned):
        label, reason = "retail", "active_trading_language"
        patterns = (RETAIL_ACTION_RE,)
    masked = cleaned
    for pattern in patterns:
        masked = pattern.sub(" ", masked)
    masked = re.sub(r"\s+", " ", masked).strip(" ，。！？!?：:；;")
    return label, reason, masked


def _topic_terms(topic: object = None, source: object = None) -> List[str]:
    values: List[object] = [topic]
    if isinstance(source, Mapping):
        values.extend((source.get("name"), source.get("source"), source.get("topic")))
    else:
        values.append(source)
    generic = {"公开社区", "东方财富股吧", "新浪股吧", "同花顺论股堂", "股吧", "行业吧"}
    terms: List[str] = []
    for value in values:
        term = str(value or "").strip()
        for suffix in ("东方财富股吧", "新浪股吧", "同花顺论股堂", "行业吧", "股吧", "吧"):
            if term.endswith(suffix):
                term = term[:-len(suffix)].strip()
                break
        if len(term) >= 2 and term not in generic and term not in terms:
            terms.append(term)
            for company_suffix in ("股份有限公司", "股份", "集团"):
                if term.endswith(company_suffix) and len(term) - len(company_suffix) >= 2:
                    alias = term[:-len(company_suffix)]
                    if alias not in terms:
                        terms.append(alias)
    return terms


def trade_switch_adjustment(text: str, topic: object = None, source: object = None) -> int:
    """识别从当前标的换到别的标的；有 topic/source 时判断换仓方向。"""

    compact = re.sub(r"\s+", "", str(text or ""))
    generic_away = re.search(
        r"(?:卖出|清仓|减仓)(?:当前|这只|本股|手中|持有的)?(?:标的|股票|个股|票)?"
        r".{0,10}(?:买入|换入)(?:别的|其他|其它|另一只|另一个)",
        compact,
    )
    if generic_away:
        return -3
    for term in sorted(_topic_terms(topic, source), key=len, reverse=True):
        escaped = re.escape(term)
        sell = re.search(rf"(?:卖出|清仓|减仓).{{0,8}}{escaped}", compact)
        buy = re.search(rf"(?:买入|加仓|换入).{{0,8}}{escaped}", compact)
        if sell and re.search(r"(?:买入|换入)", compact[sell.end():]):
            return -3
        if buy and re.search(r"(?:卖出|清仓|减仓)", compact[:buy.start()]):
            return 2
    return 0


def dual_directional_condition(text: str) -> bool:
    compact = re.sub(r"\s+", "", str(text or ""))
    bullish = re.search(r"(?:突破|站上|上破|上涨).{0,12}(?:买入|加仓|持有|看多|做多)", compact)
    bearish = re.search(r"(?:跌破|破位|下跌).{0,12}(?:卖出|减仓|清仓|止损|看空)", compact)
    bearish_scenario = re.search(r"(?:如果|假如|若|要是).{0,12}(?:下探|回落|跌破|破位|下跌)", compact)
    return bool(
        bullish and (bearish or bearish_scenario)
        and re.search(r"如果|假如|若|要是|就|则|否则", compact)
    )


def has_negating_prefix(prefix: str) -> bool:
    """只在当前分句的紧邻前缀中识别否定，避免跨逗号误反转下一分句。"""

    clause = re.split(r"[，,。！？!?；;：:]", prefix)[-1]
    nearby = clause[-5:]
    if nearby.endswith(("看不出", "没看出", "看不出来", "没看出来")):
        return False
    return any(word in nearby for word in NEGATION_WORDS)


def sentiment_score(text: str, topic: object = None, source: object = None) -> int:
    """透明的短语情绪分；每个短语每帖最多贡献一次。

    否定前缀会反转短语方向，紧邻的反讽/质疑后缀会反转正向词；同时出现
    正负证据时适度收缩，避免“龙头……天天跌”被单一标签词推成强看多。
    """

    working = str(text or "")
    positive_total = 0.0
    negative_total = 0.0
    entries = sorted([*POSITIVE.items(), *NEGATIVE.items()], key=lambda item: len(item[0]), reverse=True)
    for phrase, base_weight in entries:
        index = working.find(phrase)
        if index < 0:
            continue
        prefix = working[max(0, index - 5):index]
        suffix = working[index + len(phrase):index + len(phrase) + 9]
        weight = float(base_weight)
        if has_negating_prefix(prefix):
            weight = -weight
        elif weight > 0 and (
            any(suffix.startswith(marker) for marker in NEGATION_SUFFIXES)
            or any(marker in prefix for marker in CAUTION_PREFIXES)
        ):
            weight = -abs(weight)
        elif weight > 0 and any(marker in suffix or marker in prefix for marker in SKEPTICAL_MARKERS):
            weight = -abs(weight)
        if weight > 0:
            positive_total += weight
        elif weight < 0:
            negative_total += weight
        # 全部替换可避免短语重复刷分，也避免“暴涨”再命中“上涨”等重叠词。
        working = working.replace(phrase, " ")

    switch = trade_switch_adjustment(text, topic=topic, source=source)
    if switch > 0:
        positive_total += switch
    elif switch < 0:
        negative_total += switch
    total = positive_total + negative_total
    if positive_total and negative_total:
        total *= 0.80
    if dual_directional_condition(text):
        # “突破就买、跌破就卖”是交易计划，不是已经形成的单边方向判断。
        total *= 0.20
    if any(marker in text for marker in UNCERTAINTY_MARKERS):
        total *= 0.40
    return max(-6, min(6, int(round(total))))


def contains_any(text: str, words: Iterable[str]) -> bool:
    return any(word in text for word in words)


def contains_nonnegated(text: str, words: Iterable[str]) -> bool:
    for word in words:
        start = 0
        while True:
            index = text.find(word, start)
            if index < 0:
                break
            prefix = text[max(0, index - 5):index]
            suffix = text[index + len(word):index + len(word) + 9]
            if (
                not has_negating_prefix(prefix)
                and not any(suffix.startswith(marker) for marker in NEGATION_SUFFIXES)
                and not any(marker in prefix for marker in CAUTION_PREFIXES)
                and not any(marker in suffix for marker in SKEPTICAL_MARKERS)
            ):
                return True
            start = index + len(word)
    return False


def newcomer_flag(text: str) -> bool:
    if contains_any(text, NEWCOMER_WORDS):
        return True
    return bool(re.search(r"[?？]", text) and contains_any(text, QUESTION_WORDS))


def engagement_weight(post: Mapping[str, object], *, use_interactions: bool = True) -> float:
    comments = max(0.0, float(post.get("comments") or 0)) if use_interactions else 0.0
    likes = max(0.0, float(post.get("likes") or 0)) if use_interactions else 0.0
    interaction = min(math.log1p(comments) * 0.13 + math.log1p(likes) * 0.08, 0.65)
    kind_weight = 0.72 if post.get("kind") == "comment" else 1.0
    return kind_weight * (1.0 + interaction)


def post_age_days(post: Mapping[str, object], as_of: datetime | None = None) -> float:
    as_of = as_of or common.NOW
    published = post.get("published")
    if not isinstance(published, datetime):
        return float(LOOKBACK_DAYS)
    return (as_of - published).total_seconds() / 86400.0


def scoring_market_day(as_of: datetime | None = None) -> date:
    """Return the A-share session that owns a scoring snapshot.

    A weekend or exchange holiday update belongs to the latest completed
    trading date.  On a trading day, an update before 15:10 is also assigned
    to the previous completed session: otherwise a partial morning/afternoon
    post count would receive the same 50% weight as a full trading day.
    ``updatedAt`` still records the real collection time; this helper only
    controls the scoring window and the history-point date.
    """

    as_of = as_of or common.NOW
    local = as_of.replace(tzinfo=CN_TZ) if as_of.tzinfo is None else as_of.astimezone(CN_TZ)
    if is_trading_day(local.date()) and (local.hour, local.minute) < (15, 10):
        return latest_trading_day(local.date() - timedelta(days=1))
    return latest_trading_day(local)


def scoring_trading_days(as_of: datetime | None = None) -> List[date]:
    """Return the three scoring sessions, newest first."""

    as_of = as_of or common.NOW
    return previous_trading_days(scoring_market_day(as_of), TRADING_WINDOW_SIZE)


def published_trading_day(post: Mapping[str, object]) -> date | None:
    published = post.get("published")
    if not isinstance(published, datetime):
        return None
    local = published.replace(tzinfo=CN_TZ) if published.tzinfo is None else published.astimezone(CN_TZ)
    return local.date()


def normalized_trading_day_weights(
    as_of: datetime,
    available_days: Iterable[date],
) -> Dict[date, float]:
    """Normalise 50/30/20 only over trading days that contain real samples."""

    available = set(available_days)
    raw = {
        day: TRADING_DAY_WEIGHTS[index]
        for index, day in enumerate(scoring_trading_days(as_of))
        if day in available
    }
    total = sum(raw.values())
    if total <= 0:
        return {}
    return {day: weight / total for day, weight in raw.items()}


def trading_day_gap(previous: date, current: date) -> int:
    """Count A-share sessions after ``previous`` through ``current``."""

    if current <= previous:
        return 1
    cursor = previous + timedelta(days=1)
    count = 0
    while cursor <= current:
        if is_trading_day(cursor):
            count += 1
        cursor += timedelta(days=1)
    return max(1, count)


def signal_from_rate(rate: float, kind: str) -> float:
    if kind == "fomo":
        return round1(50.0 + 30.0 * math.tanh((rate - 0.06) / 0.07))
    if kind == "newcomer":
        return round1(50.0 + 28.0 * math.tanh((rate - 0.02) / 0.035))
    if kind == "intensity":
        return round1(50.0 + 25.0 * math.tanh((rate - 0.18) / 0.16))
    raise ValueError(kind)


def source_analysis(
    posts: Sequence[Dict[str, object]],
    as_of: datetime | None = None,
    record_type: str = MEASURED,
) -> Dict[str, object] | None:
    as_of = as_of or common.NOW
    window_days = scoring_trading_days(as_of)
    window_set = set(window_days)
    eligible: List[Dict[str, object]] = []
    for original in posts:
        if (
            not valid_text(str(original.get("title") or ""))
            or not 0.0 <= post_age_days(original, as_of) <= LOOKBACK_DAYS
            or published_trading_day(original) is None
        ):
            continue
        post = dict(original)
        post["grassrootsStyleWeight"] = grassroots_style_weight(post)
        if float(post["grassrootsStyleWeight"]) <= 0.0:
            continue
        eligible.append(post)
    visible = [
        post for post in eligible
        if published_trading_day(post) in window_set
    ]
    non_trading_excluded = sum(
        1 for post in eligible
        if not is_trading_day(published_trading_day(post))
    )
    # 回填档案先限制单一作者，再在 estimated 中按来源×发布日期做稳定限额；
    # measured 保持原有选样路径不变。
    activity_sample, _ = apply_author_daily_limit(visible)
    sample, sampling_policy = select_analysis_sample(visible, record_type)
    if not sample:
        return None
    activity_metrics = source_activity_metrics(activity_sample, as_of, record_type)
    annotated: List[Dict[str, object]] = []
    for post in sample:
        text = str(post.get("title") or "")
        topic = post.get("topic") or post.get("sourceCode")
        source = post.get("source")
        raw = sentiment_score(text, topic=topic, source=source)
        persona, evidence_reason, masked_text = classify_persona_evidence(text)
        masked_raw = sentiment_score(masked_text, topic=topic, source=source) if masked_text else 0
        annotated.append({
            **post,
            "rawScore": raw,
            "personaEvidence": persona,
            "personaEvidenceReason": evidence_reason,
            "maskedEvidenceText": masked_text,
            "maskedRawScore": masked_raw,
            "label": "看多" if raw > 0 else "看空" if raw < 0 else "中性",
            "fomoFlag": contains_nonnegated(text, FOMO_WORDS),
            "panicFlag": contains_nonnegated(text, PANIC_WORDS),
            "newcomerFlag": newcomer_flag(text),
            "intenseFlag": abs(raw) >= 2 or contains_any(text, INTENSE_WORDS) or len(re.findall(r"[!！?？]", text)) >= 2,
            "tradingDay": published_trading_day(post).isoformat() if published_trading_day(post) else None,
        })
    annotated_by_day: Dict[date, List[Dict[str, object]]] = defaultdict(list)
    for post in annotated:
        day = published_trading_day(post)
        if day is not None:
            annotated_by_day[day].append(post)
    effective_day_weights = normalized_trading_day_weights(as_of, annotated_by_day)
    daily_values: Dict[date, Dict[str, float]] = {}
    for day, day_posts in annotated_by_day.items():
        totals = defaultdict(float)
        denominator = 0.0
        for post in day_posts:
            # 正式情绪只看文本本身。同一段话不能因为某个平台累计了更多点赞/
            # 评论就获得更大方向权重，否则 measured 与历史 estimated 会形成
            # 不可比较的两套口径，也会把平台推荐算法混进社区情绪。
            weight = (
                engagement_weight(post, use_interactions=False)
                * float(post.get("grassrootsStyleWeight") or 0.0)
            )
            denominator += weight
            raw = int(post["rawScore"])
            totals["net"] += weight * math.tanh(raw / 2.2)
            for key in ("fomo", "panic", "newcomer", "intense"):
                totals[key] += weight if post[f"{key}Flag"] else 0.0
        if denominator > 0:
            daily_values[day] = {
                key: value / denominator for key, value in totals.items()
            }
    if not daily_values or not effective_day_weights:
        return None
    raw_metrics = {
        key: sum(
            effective_day_weights.get(day, 0.0) * values.get(key, 0.0)
            for day, values in daily_values.items()
        )
        for key in ("net", "fomo", "panic", "newcomer", "intense")
    }

    sampling_policy = {
        **sampling_policy,
        "scoringWindow": "latest_three_a_share_trading_days",
        "marketDate": window_days[0].isoformat(),
        "tradingDays": [day.isoformat() for day in window_days],
        "rawDayWeights": {
            day.isoformat(): TRADING_DAY_WEIGHTS[index]
            for index, day in enumerate(window_days)
        },
        "effectiveDayWeights": {
            day.isoformat(): round(weight, 6)
            for day, weight in effective_day_weights.items()
        },
        "availableTradingDayCount": len(effective_day_weights),
        "missingTradingDaysExcluded": len(window_days) - len(effective_day_weights),
        "nonTradingPostsExcluded": non_trading_excluded,
        "missingDaysAssumedNeutral": False,
    }

    median_comments = statistics.median([safe_int(post.get("comments")) for post in annotated]) if record_type == MEASURED else 0.0
    daily_equivalent = float(activity_metrics["weightedDailyPosts3d"])
    activity = 50.0 + 30.0 * math.tanh(math.log((daily_equivalent + 2.0) / 10.0) / 1.3)
    interaction = (
        50.0 + 20.0 * math.tanh(math.log1p(median_comments) / 3.0)
        if record_type == MEASURED else None
    )
    # 互动只保留为解释字段，不进入正式 attention。这样当前实测与历史回溯
    # 使用完全相同的文本/发帖量定义，并避免不同平台的推荐机制改变指数。
    attention = round1(activity)
    attention_baseline = {
        "method": "three_trading_day_weighted_post_volume",
        "status": "applied",
        "dailyEquivalent": round(daily_equivalent, 3),
        "weightedDailyPosts3d": round(daily_equivalent, 3),
        "activityScore": round1(activity),
        "interactionScore": round1(interaction) if interaction is not None else None,
        "volumeWeight": 1.0,
        "interactionWeight": 0.0,
        "interactionUsedForScoring": False,
        "tradingDays": [day.isoformat() for day in window_days],
        "effectiveDayWeights": activity_metrics["effectiveDayWeights"],
        "missingDaysAssumedZero": False,
    }
    signals = {
        "optimism": round1(50.0 + 45.0 * raw_metrics["net"]),
        "fomo": signal_from_rate(raw_metrics["fomo"], "fomo"),
        "panic": round1(100.0 * (1.0 - math.exp(-raw_metrics["panic"] / 0.12))),
        "newcomer": signal_from_rate(raw_metrics["newcomer"], "newcomer"),
        "intensity": signal_from_rate(raw_metrics["intense"], "intensity"),
        "attention": attention,
    }
    signals["heat"] = round1(
        signals["fomo"] * 0.30 + signals["newcomer"] * 0.15
        + signals["intensity"] * 0.25 + signals["attention"] * 0.30
    )
    return {
        "signals": signals,
        "raw": raw_metrics,
        "dailyRaw": [
            {
                "date": day.isoformat(),
                "rawWeight": TRADING_DAY_WEIGHTS[index],
                "effectiveWeight": round(effective_day_weights.get(day, 0.0), 6),
                "sampleCount": max(0, int(round(sum(
                    float(post.get("grassrootsStyleWeight") or 0.0)
                    for post in annotated_by_day.get(day, [])
                )))),
                "rawSampleCount": len(annotated_by_day.get(day, [])),
                "available": day in daily_values,
                "metrics": {
                    key: round(float(daily_values.get(day, {}).get(key, 0.0)), 6)
                    for key in ("net", "fomo", "panic", "newcomer", "intense")
                } if day in daily_values else None,
            }
            for index, day in enumerate(window_days)
        ],
        "posts": annotated,
        "activity": activity_metrics,
        "sampleCount": max(0, int(round(sum(
            float(post.get("grassrootsStyleWeight") or 0.0) for post in annotated
        )))),
        "rawSampleCount": len(annotated),
        "grassrootsEffectiveSample": round(sum(
            float(post.get("grassrootsStyleWeight") or 0.0) for post in annotated
        ), 3),
        "grassrootsFullWeightShare": round(
            sum(float(post.get("grassrootsStyleWeight") or 0.0) >= 0.95 for post in annotated)
            / max(1, len(annotated)),
            4,
        ),
        "activityPostCount": len(activity_sample),
        # 旧字段继续供页面使用：recent24 表示归属交易日，recent7 表示三交易日窗口。
        "recent24": sum(1 for post in activity_sample if published_trading_day(post) == window_days[0]),
        "recent7": len(activity_sample),
        "tradingWindowPosts": len(activity_sample),
        "currentTradingDayPosts": sum(
            1 for post in activity_sample if published_trading_day(post) == window_days[0]
        ),
        "tradingWindow": {
            "marketDate": window_days[0].isoformat(),
            "tradingDays": [day.isoformat() for day in window_days],
            "rawDayWeights": list(TRADING_DAY_WEIGHTS),
            "effectiveDayWeights": {
                day.isoformat(): round(weight, 6)
                for day, weight in effective_day_weights.items()
            },
            "availableTradingDayCount": len(effective_day_weights),
            "missingTradingDaysExcluded": len(window_days) - len(effective_day_weights),
            "nonTradingPostsExcluded": non_trading_excluded,
        },
        "medianComments": float(median_comments),
        "bullish": sum(1 for post in annotated if post["label"] == "看多"),
        "bearish": sum(1 for post in annotated if post["label"] == "看空"),
        "neutral": sum(1 for post in annotated if post["label"] == "中性"),
        "samplingPolicy": sampling_policy,
        "attentionBaseline": attention_baseline,
    }


def persona_evidence_diagnostics(
    analyses: Sequence[Mapping[str, object]],
    baseline_direction: float,
    as_of: datetime,
) -> Dict[str, object]:
    """汇总互斥行为证据，产出不参与正式指数的遮蔽词候选方向分。"""

    pool: List[Mapping[str, object]] = []
    for analysis in analyses:
        pool.extend(
            post for post in analysis.get("posts", [])
            if isinstance(post, Mapping) and post.get("personaEvidence") in PERSONA_EVIDENCE_KEYS
        )
    counts = Counter(str(post.get("personaEvidence")) for post in pool)
    reason_counts: Dict[str, Counter[str]] = defaultdict(Counter)
    for post in pool:
        reason_counts[str(post.get("personaEvidence"))][str(post.get("personaEvidenceReason"))] += 1

    candidates: Dict[str, Dict[str, object]] = {}
    for persona in PERSONA_EVIDENCE_KEYS:
        cohort = [post for post in pool if post.get("personaEvidence") == persona]
        sources = {str(post.get("sourceKey") or "unknown") for post in cohort}
        platforms = {str(post.get("platform") or "unknown") for post in cohort}
        if not cohort:
            candidates[persona] = {
                "available": False,
                "evidencePosts": 0,
                "sourceCount": 0,
                "platformCount": 0,
                "maskedDirectionRaw": None,
                "evidenceWeight": 0.0,
                "candidateShrunkDirection": None,
            }
            continue
        weighted_net = 0.0
        denominator = 0.0
        for post in cohort:
            weight = (0.72 if post.get("kind") == "comment" else 1.0) * (
                0.5 ** (post_age_days(post, as_of) / 7.0)
            )
            denominator += weight
            weighted_net += weight * math.tanh(safe_int(post.get("maskedRawScore")) / 2.2)
        raw_direction = round1(50.0 + 45.0 * weighted_net / max(denominator, 1e-9))
        sample_ratio = min(1.0, len(cohort) / 20.0)
        source_ratio = min(1.0, len(sources) / 3.0)
        platform_ratio = min(1.0, len(platforms) / 2.0)
        evidence_weight = min(0.65, math.sqrt(sample_ratio * source_ratio * platform_ratio))
        candidate = baseline_direction + evidence_weight * (raw_direction - baseline_direction)
        candidates[persona] = {
            "available": True,
            "evidencePosts": len(cohort),
            "sourceCount": len(sources),
            "platformCount": len(platforms),
            "maskedDirectionRaw": raw_direction,
            "evidenceWeight": round(evidence_weight, 3),
            "candidateShrunkDirection": round1(candidate),
        }
    return {
        "status": "experimental_not_used_in_formal_scores",
        "formalScoresUnchanged": True,
        "interpretation": {
            "baoma": "家庭/生活资金或稳健长期型表达，不推断真实身份",
            "novice": "明确提问、求教或首次入市型表达",
            "retail": "明确买卖、仓位或主动交易型表达",
        },
        "exclusivePriority": list(PERSONA_EVIDENCE_KEYS),
        "maskedBeforeCandidateScoring": True,
        "evidenceCounts": {key: int(counts.get(key, 0)) for key in PERSONA_EVIDENCE_KEYS},
        "reasonCounts": {
            key: dict(reason_counts.get(key, Counter())) for key in PERSONA_EVIDENCE_KEYS
        },
        "candidates": candidates,
    }


def build_platform_calibration(
    results: Mapping[str, Dict[str, object]],
    as_of: datetime | None = None,
    record_type: str = MEASURED,
) -> Dict[str, Dict[str, List[float]]]:
    """建立当日的平台内参照分布，修正页面容量和用户语言的结构差异。"""
    as_of = as_of or common.NOW
    calibration: Dict[str, Dict[str, List[float]]] = defaultdict(lambda: defaultdict(list))
    for source in results.values():
        analysis = source_analysis(source.get("posts", []), as_of, record_type)
        if not analysis:
            continue
        platform = str(source.get("platform") or "unknown")
        for key in SIGNAL_KEYS:
            calibration[platform][key].append(float(analysis["signals"][key]))
        activity = analysis.get("activity") if isinstance(analysis.get("activity"), Mapping) else {}
        calibration[platform]["activityVelocity"].append(
            float(activity.get("logPostingVelocity") or 0.0)
        )
        calibration[platform]["activityBreadth"].append(
            float(activity.get("uniqueAuthorRatio3d") or activity.get("uniqueAuthorRatio24") or 0.0)
        )
    return {
        platform: {key: sorted(values) for key, values in signals.items()}
        for platform, signals in calibration.items()
    }


def percentile_score(
    values: Sequence[float],
    value: float,
    low: float = 20.0,
    high: float = 80.0,
) -> float:
    if len(values) < 8:
        return 50.0
    lower = sum(1 for candidate in values if candidate < value)
    equal = sum(1 for candidate in values if candidate == value)
    percentile = (lower + 0.5 * max(equal, 1)) / len(values)
    # 平台内最冷/最热不触碰 0/100，避免单日横截面制造虚假极值。
    return low + (high - low) * percentile


def calibrate_source_analysis(
    analysis: Dict[str, object],
    platform: str,
    calibration: Mapping[str, Mapping[str, Sequence[float]]],
) -> Dict[str, object]:
    signals = dict(analysis["signals"])
    platform_reference = calibration.get(platform, {})
    for key in SIGNAL_KEYS:
        absolute = float(signals[key])
        reference = platform_reference.get(key, [])
        if len(reference) < 8:
            continue
        relative = percentile_score(reference, absolute)
        absolute_weight = ABSOLUTE_SIGNAL_WEIGHT[key]
        signals[key] = round1(absolute * absolute_weight + relative * (1.0 - absolute_weight))
    activity = dict(analysis.get("activity") or {})
    activity_reference = platform_reference.get("activityVelocity", [])
    breadth_reference = platform_reference.get("activityBreadth", [])
    if len(activity_reference) >= 8:
        velocity_score = percentile_score(
            activity_reference,
            float(activity.get("logPostingVelocity") or 0.0),
            low=15.0,
            high=85.0,
        )
        breadth_score = (
            percentile_score(
                breadth_reference,
                float(activity.get("uniqueAuthorRatio3d") or activity.get("uniqueAuthorRatio24") or 0.0),
                low=25.0,
                high=75.0,
            )
            if len(breadth_reference) >= 8 else 50.0
        )
        activity["velocityScore"] = round1(velocity_score)
        activity["breadthScore"] = round1(breadth_score)
        activity["relativeScore"] = round1(
            ACTIVITY_VELOCITY_WEIGHT * velocity_score
            + ACTIVITY_BREADTH_WEIGHT * breadth_score
        )
    else:
        activity["relativeScore"] = round1(signals.get("attention", 50.0))
        activity["velocityScore"] = activity["relativeScore"]
        activity["breadthScore"] = 50.0
    activity["platformReferenceCount"] = len(activity_reference)
    signals["heat"] = round1(
        signals["fomo"] * 0.30 + signals["newcomer"] * 0.15
        + signals["intensity"] * 0.25 + signals["attention"] * 0.30
    )
    return {**analysis, "signals": signals, "activity": activity}


FAIR_SIGNAL_KEYS = ("optimism", "fomo", "panic", "newcomer", "intensity", "attention")
FAIR_SIGNAL_BASELINES = {
    "optimism": 50.0,
    "fomo": 50.0,
    "panic": 0.0,
    "newcomer": 50.0,
    "intensity": 50.0,
    "attention": 50.0,
}


def _daily_absolute_signals(metrics: Mapping[str, object]) -> Dict[str, float]:
    """Convert one platform/day's text rates to the public six-signal scale."""

    net = float(metrics.get("net") or 0.0)
    fomo = max(0.0, float(metrics.get("fomo") or 0.0))
    panic = max(0.0, float(metrics.get("panic") or 0.0))
    newcomer = max(0.0, float(metrics.get("newcomer") or 0.0))
    intense = max(0.0, float(metrics.get("intense") or 0.0))
    return {
        "optimism": round1(50.0 + 45.0 * net),
        "fomo": signal_from_rate(fomo, "fomo"),
        "panic": round1(100.0 * (1.0 - math.exp(-panic / 0.12))),
        "newcomer": signal_from_rate(newcomer, "newcomer"),
        "intensity": signal_from_rate(intense, "intensity"),
    }


def verified_zero_days_for_source(
    source: Mapping[str, object],
    trading_days: Sequence[date],
    as_of: datetime,
) -> set[str]:
    """Return only days for which a chronological collector proves absence.

    A missing row is not a zero.  We require a head-to-boundary chronological
    read, a fetch made after the completed scoring session, and a raw timestamp
    older than the candidate day.  THS hot_feed is intentionally never eligible.
    """

    if str(source.get("platform") or "") == "ths" or not bool(source.get("chronological")):
        return set()
    if bool(source.get("rawRowsEstimated")):
        return set()
    coverage_status = str(source.get("coverageStatus") or "")
    coverage_proved = bool(source.get("thirdTradingDayReached")) or coverage_status in {
        "third_trading_day_reached",
        "source_exhausted_before_third_trading_day",
    }
    if not coverage_proved:
        return set()
    oldest = parse_time(source.get("oldestSeen"))
    fetched = parse_time(source.get("fetchedAt"))
    if oldest is None or fetched is None:
        return set()
    market_day = scoring_market_day(as_of)
    session_complete = datetime(
        market_day.year,
        market_day.month,
        market_day.day,
        15,
        10,
        tzinfo=CN_TZ,
    )
    if fetched < session_complete:
        return set()
    return {
        day.isoformat()
        for day in trading_days
        if oldest.date() < day <= market_day
    }


def build_daily_calibrated_source_rows(
    results: Mapping[str, Dict[str, object]],
    analyses: Mapping[str, Mapping[str, object] | None],
    trading_days: Sequence[date],
    as_of: datetime,
) -> Dict[str, Dict[str, Dict[str, object]]]:
    """Calibrate each source inside the same platform and the same trading day.

    Emotion keeps its absolute textual meaning (70%-75%) and uses the platform
    percentile only as a capacity/language correction.  Attention is purely a
    same-platform daily percentile, so a 100-row page cannot beat a 50-row page
    merely because the website exposes more rows.
    """

    base_rows: Dict[str, Dict[str, Dict[str, object]]] = {}
    references: Dict[str, Dict[str, Dict[str, List[float]]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(list))
    )
    for source_key, source in results.items():
        platform = str(source.get("platform") or "unknown")
        analysis = analyses.get(source_key)
        raw_rows = analysis.get("dailyRaw", []) if isinstance(analysis, Mapping) else []
        raw_by_day = {
            str(row.get("date")): row
            for row in raw_rows
            if isinstance(row, Mapping) and row.get("date")
        }
        activity = analysis.get("activity", {}) if isinstance(analysis, Mapping) else {}
        activity_rows = activity.get("dailyPostCounts", []) if isinstance(activity, Mapping) else []
        activity_by_day = {
            str(row.get("date")): row
            for row in activity_rows
            if isinstance(row, Mapping) and row.get("date")
        }
        verified_zeros = verified_zero_days_for_source(source, trading_days, as_of)
        source_days: Dict[str, Dict[str, object]] = {}
        for day in trading_days:
            day_key = day.isoformat()
            raw_row = raw_by_day.get(day_key)
            activity_row = activity_by_day.get(day_key, {})
            if isinstance(raw_row, Mapping) and bool(raw_row.get("available")):
                raw_metrics = raw_row.get("metrics") if isinstance(raw_row.get("metrics"), Mapping) else {}
                signals = _daily_absolute_signals(raw_metrics)
                volume = max(
                    0.0,
                    float(activity_row.get("equivalentPosts") or activity_row.get("postCount") or 0.0),
                )
                post_count = max(0, safe_int(activity_row.get("postCount"), safe_int(raw_row.get("sampleCount"))))
                unique_authors = max(0, safe_int(activity_row.get("uniqueAuthors")))
                breadth = unique_authors / post_count if post_count else 0.0
                source_days[day_key] = {
                    "status": "observed",
                    "sampleCount": max(0, safe_int(raw_row.get("sampleCount"))),
                    "signals": signals,
                    "volume": volume,
                    "uniqueAuthorRatio": breadth,
                }
                for signal_key, value in signals.items():
                    references[platform][day_key][signal_key].append(float(value))
                references[platform][day_key]["volume"].append(volume)
                references[platform][day_key]["breadth"].append(breadth)
            elif day_key in verified_zeros:
                source_days[day_key] = {
                    "status": "verified_zero",
                    "sampleCount": 0,
                    "volume": 0.0,
                }
                references[platform][day_key]["volume"].append(0.0)
                references[platform][day_key]["breadth"].append(0.0)
            else:
                source_days[day_key] = {"status": "unobserved", "sampleCount": 0}
        base_rows[source_key] = source_days

    calibrated: Dict[str, Dict[str, Dict[str, object]]] = {}
    for source_key, source_days in base_rows.items():
        platform = str(results[source_key].get("platform") or "unknown")
        calibrated[source_key] = {}
        for day_key, row in source_days.items():
            if row.get("status") != "observed":
                calibrated[source_key][day_key] = dict(row)
                continue
            reference = references[platform][day_key]
            signals = dict(row.get("signals") or {})
            for signal_key in ("optimism", "fomo", "panic", "newcomer", "intensity"):
                absolute = float(signals.get(signal_key, FAIR_SIGNAL_BASELINES[signal_key]))
                values = reference.get(signal_key, [])
                if len(values) >= 8:
                    relative = percentile_score(values, absolute, low=20.0, high=80.0)
                    absolute_weight = ABSOLUTE_SIGNAL_WEIGHT.get(signal_key, 0.75)
                    signals[signal_key] = round1(
                        absolute_weight * absolute + (1.0 - absolute_weight) * relative
                    )
            volume_values = reference.get("volume", [])
            breadth_values = reference.get("breadth", [])
            if len(volume_values) >= 8:
                volume_score = percentile_score(
                    volume_values,
                    float(row.get("volume") or 0.0),
                    low=15.0,
                    high=85.0,
                )
                breadth_score = (
                    percentile_score(
                        breadth_values,
                        float(row.get("uniqueAuthorRatio") or 0.0),
                        low=25.0,
                        high=75.0,
                    )
                    if len(breadth_values) >= 8 else 50.0
                )
                signals["attention"] = round1(
                    ACTIVITY_VELOCITY_WEIGHT * volume_score
                    + ACTIVITY_BREADTH_WEIGHT * breadth_score
                )
            else:
                signals["attention"] = 50.0
            calibrated[source_key][day_key] = {
                **row,
                "signals": signals,
                "calibrationReferenceCount": len(volume_values),
            }
    return calibrated


def _fair_source_rows(
    results: Mapping[str, Dict[str, object]],
    source_keys: Sequence[str],
    analyses: Mapping[str, Mapping[str, object] | None],
    daily_rows: Mapping[str, Mapping[str, Mapping[str, object]]],
    unit_for_source: Mapping[str, str],
) -> List[Dict[str, object]]:
    rows: List[Dict[str, object]] = []
    for source_key in source_keys:
        source = results.get(source_key)
        unit_key = str(unit_for_source.get(source_key) or "")
        if not isinstance(source, Mapping) or not unit_key:
            continue
        rows.append({
            "sourceKey": source_key,
            "unitKey": unit_key,
            "companyKey": unit_key,
            "channel": str(source.get("platform") or "unknown"),
            "platform": str(source.get("platform") or "unknown"),
            "analysis": analyses.get(source_key) or {},
            "dailySignals": daily_rows.get(source_key, {}),
        })
    return rows


def _summarize_fairness(
    fair: Dict[str, object],
    unit_names: Mapping[str, str],
    source_rows: Sequence[Mapping[str, object]],
    trading_days: Sequence[date],
    channel_specs: Mapping[str, Mapping[str, object]],
) -> Dict[str, object]:
    diagnostics = dict(fair.get("diagnostics") or {})
    platform_summary: List[Dict[str, object]] = []
    for raw in diagnostics.get("platformSummary", []):
        if not isinstance(raw, Mapping):
            continue
        key = str(raw.get("key") or raw.get("channel") or "")
        platform_summary.append({
            **raw,
            "key": key,
            "name": PLATFORM_NAMES.get(key, key),
            "volumeEligible": bool(raw.get("allowAttention", key != "ths")),
            "formalWeightMeaning": "目标席位固定25%；证据不足部分收缩到中性，不转给其他渠道",
        })
    diagnostics["platformSummary"] = platform_summary

    labelled_units: Dict[str, List[Dict[str, object]]] = {}
    for channel, raw_rows in (diagnostics.get("unitWeights") or {}).items():
        labelled_units[str(channel)] = [
            {**dict(row), "name": unit_names.get(str(row.get("key") or ""), str(row.get("key") or ""))}
            for row in raw_rows if isinstance(row, Mapping)
        ] if isinstance(raw_rows, Sequence) else []
    diagnostics["unitWeights"] = labelled_units

    # Compatibility summary for the existing representative-company cards.
    company_keys = [
        key for key in unit_names
        if any(
            str(spec.get("mode") or "") == "company"
            and key in [str(item) for item in spec.get("expectedUnits", [])]
            for spec in channel_specs.values()
        )
    ]
    company_weights: List[Dict[str, object]] = []
    for company_key in company_keys:
        target = 0.0
        influence = 0.0
        for channel, spec in channel_specs.items():
            expected = [str(item) for item in spec.get("expectedUnits", [])]
            if str(spec.get("mode") or "") != "company" or company_key not in expected:
                continue
            target += 0.25 / max(1, len(expected))
            for row in labelled_units.get(str(channel), []):
                if str(row.get("key") or "") == company_key:
                    influence += float(row.get("formalInfluence") or 0.0)
        company_weights.append({
            "key": company_key,
            "name": unit_names.get(company_key, company_key),
            "targetWeight": round(target, 6),
            "effectiveWeight": round(influence, 6),
            "neutralisedWeight": round(max(0.0, target - influence), 6),
        })
    diagnostics["companyWeights"] = company_weights
    diagnostics["expectedCompanyCount"] = len(company_keys)
    observed_company_keys = {
        str(row.get("unitKey") or "")
        for row in source_rows
        if str(row.get("unitKey") or "") in company_keys and bool((row.get("analysis") or {}).get("sampleCount"))
    }
    diagnostics["providedCompanyCount"] = len(observed_company_keys)

    daily_diagnostics = [
        row for row in diagnostics.get("effectiveDayWeights", []) if isinstance(row, Mapping)
    ]
    point_coverage = diagnostics.get("channelPointCoverage") if isinstance(diagnostics.get("channelPointCoverage"), Mapping) else {}
    coverage = sum(
        float((values or {}).get("optimism") or 0.0)
        for values in point_coverage.values() if isinstance(values, Mapping)
    ) / max(1, len(FAIR_CHANNELS))
    latest_channels = daily_diagnostics[0].get("channels", {}) if daily_diagnostics else {}
    latest_observed = sum(
        isinstance(row, Mapping) and str(row.get("status") or "") == "observed"
        for row in latest_channels.values()
    ) if isinstance(latest_channels, Mapping) else 0
    reliability = float(diagnostics.get("reliabilityPercent") or 0.0)

    base_composite = float((fair.get("scores") or {}).get("composite", 50.0))
    sensitivity_values = [base_composite]
    for omitted_channel in FAIR_CHANNELS:
        if any(str(row.get("channel") or "") == omitted_channel for row in source_rows):
            trial_rows = [
                row for row in source_rows
                if str(row.get("channel") or "") != omitted_channel
            ]
            trial = aggregate_channel_fairness(
                trial_rows,
                [day.isoformat() for day in trading_days],
                channel_specs,
            )
            sensitivity_values.append(float((trial.get("scores") or {}).get("composite", 50.0)))
    stability_low = min(sensitivity_values)
    stability_high = max(sensitivity_values)
    stability_delta = max(abs(value - base_composite) for value in sensitivity_values)
    concentration = diagnostics.get("concentration") if isinstance(diagnostics.get("concentration"), Mapping) else {}
    observed_channels = safe_int((fair.get("metrics") or {}).get("observedChannelCount"))
    rank_eligible = bool(
        fair.get("available")
        and observed_channels >= 3
        and coverage >= 0.45
        and latest_observed >= 2
        and reliability >= 20.0
        and stability_delta <= 10.0
        and not bool(concentration.get("capBreached"))
    )
    if reliability >= 55.0 and coverage >= 0.80 and observed_channels == 4 and stability_delta <= 5.0:
        confidence_label = "高"
    elif reliability >= 20.0 and coverage >= 0.45 and observed_channels >= 3 and stability_delta <= 10.0:
        confidence_label = "中"
    else:
        confidence_label = "低"
    diagnostics.update({
        "modelVersion": FAIRNESS_MODEL_VERSION,
        # Compatibility field retained; the precise meaning is that sample
        # proportions never buy a larger seat. Each unit's own n may only
        # shrink that fixed seat toward neutral.
        "formalPointEstimateNotSampleWeighted": True,
        "formalPointEstimateNotSampleProportionWeighted": True,
        "sampleCountAffectsOwnNeutralShrinkOnly": True,
        "fixedChannelTargetWeight": 0.25,
        "channelWeightsNeverRedistributed": True,
        "weightedCompanyCoverage": round(coverage, 6),
        "weightedChannelCoverage": round(coverage, 6),
        "latestObservedCompanyCount": len(observed_company_keys),
        "latestObservedChannelCount": latest_observed,
        "observedChannelCount": observed_channels,
        "rankEligible": rank_eligible,
        "confidenceLabel": confidence_label,
        "stabilityBand": {
            "type": "leave_one_channel_out",
            "low": round(stability_low, 1),
            "high": round(stability_high, 1),
            "maxDelta": round(stability_delta, 1),
            "isStatisticalConfidenceInterval": False,
        },
    })
    return diagnostics


def score_fair_group(
    results: Mapping[str, Dict[str, object]],
    source_keys: Sequence[str],
    analyses: Mapping[str, Mapping[str, object] | None],
    daily_rows: Mapping[str, Mapping[str, Mapping[str, object]]],
    unit_for_source: Mapping[str, str],
    unit_names: Mapping[str, str],
    trading_days: Sequence[date],
    channel_specs: Mapping[str, Mapping[str, object]],
) -> Dict[str, object]:
    source_rows = _fair_source_rows(
        results,
        source_keys,
        analyses,
        daily_rows,
        unit_for_source,
    )
    fair = aggregate_channel_fairness(
        source_rows,
        [day.isoformat() for day in trading_days],
        channel_specs,
    )
    fair["diagnostics"] = _summarize_fairness(
        fair,
        unit_names,
        source_rows,
        trading_days,
        channel_specs,
    )
    volume_rows = [
        row for row in source_rows
        if str(row.get("channel") or "") != "ths"
        and isinstance(row.get("analysis"), Mapping)
    ]
    lower_bound = sum(
        float((row.get("analysis", {}).get("activity") or {}).get("weightedDailyPosts3d") or 0.0)
        for row in volume_rows
    )
    expected_volume_units = sum(
        len(spec.get("expectedUnits", []))
        for channel, spec in channel_specs.items()
        if bool(spec.get("allowAttention", True))
    )
    observed_volume_units = len({
        (str(row.get("channel") or ""), str(row.get("unitKey") or ""))
        for row in volume_rows if bool((row.get("analysis") or {}).get("sampleCount"))
    })
    fair["metrics"] = {
        **dict(fair.get("metrics") or {}),
        "coverageAdjustedVolume": round(lower_bound, 3),
        "weightedVolumeLowerBound": round(lower_bound, 3),
        "volumeCoverage": round(observed_volume_units / max(1, expected_volume_units), 6),
    }
    return fair


def capped_distribution(raw_weights: Sequence[float], cap: float, target: float = 1.0) -> List[float]:
    if not raw_weights or target <= 0:
        return [0.0 for _ in raw_weights]
    target = min(target, cap * len(raw_weights))
    remaining = set(range(len(raw_weights)))
    result = [0.0] * len(raw_weights)
    remaining_target = target
    while remaining and remaining_target > 1e-9:
        total = sum(max(raw_weights[index], 1e-9) for index in remaining)
        newly_capped: List[int] = []
        for index in remaining:
            proposed = remaining_target * max(raw_weights[index], 1e-9) / total
            if proposed >= cap - 1e-9:
                result[index] = cap
                newly_capped.append(index)
        if not newly_capped:
            for index in remaining:
                result[index] = remaining_target * max(raw_weights[index], 1e-9) / total
            break
        for index in newly_capped:
            remaining.remove(index)
            remaining_target -= cap
    return result


def select_samples(
    analyses: Sequence[Dict[str, object]],
    limit: int = 10,
    as_of: datetime | None = None,
    record_type: str = MEASURED,
) -> List[Dict[str, object]]:
    as_of = as_of or common.NOW
    pool: List[Dict[str, object]] = []
    for analysis in analyses:
        pool.extend(analysis.get("posts", []))
    pool.sort(
        key=lambda post: (
            abs(int(post.get("rawScore") or 0)) * 2.5
            + (math.log1p(safe_int(post.get("comments"))) if record_type == MEASURED else 0.0)
            + (2.0 if post_age_days(post, as_of) <= 1 else 0.0)
            - post_age_days(post, as_of) * 0.05
        ),
        reverse=True,
    )
    selected: List[Dict[str, object]] = []
    platform_counts: Dict[str, int] = defaultdict(int)
    for post in pool:
        platform = str(post.get("platform") or "unknown")
        if platform_counts[platform] >= 4:
            continue
        selected.append({
            "title": post.get("title"),
            "label": post.get("label"),
            "score": safe_int(post.get("rawScore")),
            "comments": safe_int(post.get("comments")) if record_type == MEASURED else 0,
            "clicks": safe_int(post.get("clicks")) if record_type == MEASURED else 0,
            "source": post.get("source") or PLATFORM_NAMES.get(platform, "公开社区"),
            "platform": platform,
            "platformName": PLATFORM_NAMES.get(platform, platform),
            "publishTime": post.get("publishTime"),
        })
        platform_counts[platform] += 1
        if len(selected) >= limit:
            break
    return selected


def analyze_group(
    posts: Sequence[Dict[str, object]],
    calibration: Mapping[str, Mapping[str, Sequence[float]]] | None = None,
    as_of: datetime | None = None,
    record_type: str = MEASURED,
) -> Dict[str, object]:
    as_of = as_of or common.NOW
    by_source: Dict[str, List[Dict[str, object]]] = defaultdict(list)
    for post in posts:
        by_source[str(post.get("sourceKey") or "unknown")].append(post)
    source_rows: List[Tuple[str, Dict[str, object]]] = []
    for source_key, source_posts in by_source.items():
        analysis = source_analysis(source_posts, as_of, record_type)
        if analysis:
            platform = str(source_posts[0].get("platform") or source_key.split(":", 1)[0])
            if calibration:
                analysis = calibrate_source_analysis(analysis, platform, calibration)
            source_rows.append((source_key, analysis))

    if not source_rows:
        empty = {key: 50.0 for key in (*SIGNAL_KEYS, "heat")}
        empty["panic"] = 0.0
        return {
            "available": False,
            "signals": empty,
            "scores": score_personas(empty, 50.0),
            "diagnostics": {
                "totalPosts": len(posts), "recentPosts": 0, "recent7Posts": 0,
                "samplePosts": 0, "bullishPosts": 0, "bearishPosts": 0,
                "neutralPosts": 0, "bullishRatio": 0.0, "bearishRatio": 0.0,
                "fomoRate": 0.0, "panicRate": 0.0, "newcomerRate": 0.0,
                "platformCount": 0, "sourceCount": 0, "activityIndex": 50.0,
                "estimatedDailyPosts": 0.0, "uniqueAuthors24": 0,
                "weightedDailyPosts3d": 0.0, "tradingWindowPosts": 0, "uniqueAuthors3d": 0,
                "personaEvidence": persona_evidence_diagnostics([], 50.0, as_of),
            },
            "samplePosts": [], "platforms": [], "breadth": 50.0,
        }

    by_platform: Dict[str, List[Tuple[str, Dict[str, object]]]] = defaultdict(list)
    for source_key, analysis in source_rows:
        platform = source_key.split(":", 1)[0]
        by_platform[platform].append((source_key, analysis))

    platform_rows: List[Dict[str, object]] = []
    for platform, rows in by_platform.items():
        reliability = [min(1.0, math.sqrt(float(item["sampleCount"]) / 20.0)) for _, item in rows]
        source_cap = 1.0 if len(rows) == 1 else 0.60 if len(rows) == 2 else 0.55
        source_weights = capped_distribution(reliability, cap=source_cap, target=1.0)
        signals = {
            key: round1(sum(weight * float(item["signals"][key]) for weight, (_, item) in zip(source_weights, rows)))
            for key in (*SIGNAL_KEYS, "panic", "heat")
        }
        raw = {
            key: sum(weight * float(item["raw"][key]) for weight, (_, item) in zip(source_weights, rows))
            for key in ("net", "fomo", "panic", "newcomer", "intense")
        }
        activity_rows = [item.get("activity", {}) for _, item in rows]
        activity_relative = sum(
            weight * float(activity.get("relativeScore") or 50.0)
            for weight, activity in zip(source_weights, activity_rows)
        )
        platform_rows.append({
            "key": platform,
            "name": PLATFORM_NAMES.get(platform, platform),
            # 同花顺当前公开端点是 hot_feed，不是严格时间流；它可以参与
            # 文本情绪，但在找到可验证时间流前不参与发帖速度排名。
            "activityEligible": platform in {"eastmoney", "sina"},
            "signals": signals,
            "raw": raw,
            "sampleCount": sum(int(item["sampleCount"]) for _, item in rows),
            "sourceCount": len(rows),
            "recent24": sum(int(item["recent24"]) for _, item in rows),
            "activity": {
                "relativeScore": round1(activity_relative),
                "postingVelocity": round(sum(
                    float(activity.get("postingVelocity") or 0.0)
                    for activity in activity_rows
                ), 3),
                "weightedDailyPosts3d": round(sum(
                    float(activity.get("weightedDailyPosts3d") or activity.get("postingVelocity") or 0.0)
                    for activity in activity_rows
                ), 3),
                "uniqueAuthors3d": sum(
                    safe_int(activity.get("uniqueAuthors3d")) for activity in activity_rows
                ),
                "uniqueAuthors24": sum(
                    safe_int(activity.get("uniqueAuthors24")) for activity in activity_rows
                ),
                "lowerBoundSourceCount": sum(
                    bool(activity.get("lowerBound")) for activity in activity_rows
                ),
            },
            "reliability": min(1.0, math.sqrt(sum(int(item["sampleCount"]) for _, item in rows) / 24.0)),
        })

    # 缺平台属于覆盖度问题，不是“中性情绪”。只在真实可用的平台之间归一化，
    # 再通过 diagnostics / history.coverage 降低置信度，避免默认 50 污染指数。
    platform_cap = 1.0 if len(platform_rows) == 1 else 0.65 if len(platform_rows) == 2 else 0.40
    platform_weights = capped_distribution(
        [float(row["reliability"]) for row in platform_rows],
        cap=platform_cap,
        target=1.0,
    )
    signals: Dict[str, float] = {}
    for key in SIGNAL_KEYS:
        value = normalized_weighted_average(
            (weight, float(row["signals"][key])) for weight, row in zip(platform_weights, platform_rows)
        )
        signals[key] = round1(value if value is not None else 50.0)
    panic_value = normalized_weighted_average(
        (weight, float(row["signals"]["panic"])) for weight, row in zip(platform_weights, platform_rows)
    )
    signals["panic"] = round1(panic_value if panic_value is not None else 0.0)
    signals["heat"] = round1(
        signals["fomo"] * 0.30 + signals["newcomer"] * 0.15
        + signals["intensity"] * 0.25 + signals["attention"] * 0.30
    )
    activity_index_value = normalized_weighted_average(
        (
            weight if bool(row.get("activityEligible")) else 0.0,
            float(row.get("activity", {}).get("relativeScore") or 50.0),
        )
        for weight, row in zip(platform_weights, platform_rows)
    )
    activity_index = round1(activity_index_value if activity_index_value is not None else signals["attention"])

    confidence = min(1.0, len(source_rows) / 5.0)
    hot_share = sum(1 for _, analysis in source_rows if float(analysis["signals"]["heat"]) >= 50.0) / len(source_rows)
    breadth = round1(50.0 + (hot_share - 0.5) * 100.0 * confidence)
    scores = score_personas(signals, breadth)

    annotated = [analysis for _, analysis in source_rows]
    persona_diagnostics = persona_evidence_diagnostics(annotated, signals["optimism"], as_of)
    sample_count = sum(int(item["sampleCount"]) for item in annotated)
    bullish = sum(int(item["bullish"]) for item in annotated)
    bearish = sum(int(item["bearish"]) for item in annotated)
    neutral = sum(int(item["neutral"]) for item in annotated)
    raw_weights = [int(item["sampleCount"]) for item in annotated]
    raw_total = max(sum(raw_weights), 1)
    raw_aggregate = {
        key: sum(weight * float(item["raw"][key]) for weight, item in zip(raw_weights, annotated)) / raw_total
        for key in ("fomo", "panic", "newcomer")
    }
    for weight, row in zip(platform_weights, platform_rows):
        row["weight"] = round(weight * 100.0, 1)
        row.pop("reliability", None)
    attention_status = Counter(
        str(item.get("attentionBaseline", {}).get("status") or "unknown") for item in annotated
    )
    attention_reasons = Counter(
        str(item.get("attentionBaseline", {}).get("reason"))
        for item in annotated if item.get("attentionBaseline", {}).get("reason")
    )
    sampling_rows = [item.get("samplingPolicy", {}) for item in annotated]
    window_days = scoring_trading_days(as_of)
    daily_count_map: Dict[str, Dict[str, float]] = {
        day.isoformat(): {"postCount": 0.0, "equivalentPosts": 0.0, "uniqueAuthors": 0.0}
        for day in window_days
    }
    for item in annotated:
        activity = item.get("activity") if isinstance(item.get("activity"), Mapping) else {}
        rows = activity.get("dailyPostCounts") if isinstance(activity.get("dailyPostCounts"), list) else []
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            day_text = str(row.get("date") or "")
            if day_text not in daily_count_map:
                continue
            daily_count_map[day_text]["postCount"] += max(0, safe_int(row.get("postCount")))
            daily_count_map[day_text]["equivalentPosts"] += max(0.0, float(row.get("equivalentPosts") or 0.0))
            daily_count_map[day_text]["uniqueAuthors"] += max(0, safe_int(row.get("uniqueAuthors")))
    group_effective_weights = normalized_trading_day_weights(
        as_of,
        (
            date.fromisoformat(day_text)
            for day_text, counts in daily_count_map.items()
            if counts["postCount"] > 0
        ),
    )
    daily_post_counts = [
        {
            "date": day.isoformat(),
            "rawWeight": TRADING_DAY_WEIGHTS[index],
            "effectiveWeight": round(group_effective_weights.get(day, 0.0), 6),
            "postCount": int(daily_count_map[day.isoformat()]["postCount"]),
            "equivalentPosts": round(daily_count_map[day.isoformat()]["equivalentPosts"], 1),
            "uniqueAuthors": int(daily_count_map[day.isoformat()]["uniqueAuthors"]),
            "available": daily_count_map[day.isoformat()]["postCount"] > 0,
        }
        for index, day in enumerate(window_days)
    ]
    diagnostics = {
        "totalPosts": len(posts),
        "recentPosts": sum(int(item["recent24"]) for item in annotated),
        "recent7Posts": sum(int(item["recent7"]) for item in annotated),
        "samplePosts": sample_count,
        "bullishPosts": bullish,
        "bearishPosts": bearish,
        "neutralPosts": neutral,
        "bullishRatio": round(bullish / max(sample_count, 1) * 100.0, 1),
        "bearishRatio": round(bearish / max(sample_count, 1) * 100.0, 1),
        "fomoRate": round(raw_aggregate["fomo"] * 100.0, 1),
        "panicRate": round(raw_aggregate["panic"] * 100.0, 1),
        "newcomerRate": round(raw_aggregate["newcomer"] * 100.0, 1),
        "platformCount": len(platform_rows),
        "sourceCount": len(source_rows),
        "activityIndex": activity_index,
        "estimatedDailyPosts": round(sum(
            float(item.get("activity", {}).get("postingVelocity") or 0.0)
            for item in annotated
        ), 1),
        "weightedDailyPosts3d": round(sum(
            float(item.get("activity", {}).get("weightedDailyPosts3d") or 0.0)
            for item in annotated
        ), 1),
        "tradingDays": [day.isoformat() for day in window_days],
        "dailyPostCounts": daily_post_counts,
        "currentTradingDayPosts": int(daily_post_counts[0]["postCount"]) if daily_post_counts else 0,
        "activityVelocityWeight": ACTIVITY_VELOCITY_WEIGHT,
        "activityBreadthWeight": ACTIVITY_BREADTH_WEIGHT,
        "tradingWindowPosts": sum(
            safe_int(item.get("tradingWindowPosts")) for item in annotated
        ),
        "uniqueAuthors3d": sum(
            safe_int(item.get("activity", {}).get("uniqueAuthors3d")) for item in annotated
        ),
        "uniqueAuthors24": sum(
            safe_int(item.get("activity", {}).get("uniqueAuthors24")) for item in annotated
        ),
        "activityLowerBoundSourceCount": sum(
            bool(item.get("activity", {}).get("lowerBound")) for item in annotated
        ),
        "available": True,
        "personaEvidence": persona_diagnostics,
        "samplingPolicy": {
            "mode": record_type,
            "capPerSourcePublishedDay": ESTIMATED_SOURCE_DAY_LIMIT if record_type != MEASURED else None,
            "postsBefore": sum(safe_int(item.get("postsBefore")) for item in sampling_rows),
            "postsAfterAuthorLimit": sum(safe_int(item.get("postsAfterAuthorLimit")) for item in sampling_rows),
            "postsSelected": sum(safe_int(item.get("postsSelected")) for item in sampling_rows),
            "activityPosts": sum(safe_int(item.get("activityPostCount")) for item in annotated),
            "sourceDayBucketsCapped": sum(safe_int(item.get("sourceDayBucketsCapped")) for item in sampling_rows),
            "selectionUsesSentiment": False,
        },
        "attentionBaseline": {
            "mode": record_type,
            "method": "three_trading_day_weighted_post_volume",
            "sourceStatusCounts": dict(attention_status),
            "fallbackReasons": dict(attention_reasons),
            "missingDaysAssumedZero": False,
            "tradingDayWeights": list(TRADING_DAY_WEIGHTS),
            "usesFutureDates": False,
            "usesInteractions": False,
        },
    }
    return {
        "available": True,
        "signals": signals,
        "scores": scores,
        "diagnostics": diagnostics,
        "samplePosts": select_samples(annotated, as_of=as_of, record_type=record_type),
        "platforms": platform_rows,
        "breadth": breadth,
    }


def score_personas(signals: Mapping[str, float], breadth: float) -> Dict[str, int]:
    optimism = float(signals.get("optimism", 50.0))
    fomo = float(signals.get("fomo", 50.0))
    newcomer = float(signals.get("newcomer", 50.0))
    intensity = float(signals.get("intensity", 50.0))
    attention = float(signals.get("attention", 50.0))
    baoma = (
        optimism * 0.25 + fomo * 0.25 + newcomer * 0.15
        + intensity * 0.15 + attention * 0.15 + breadth * 0.05
    )
    novice = (
        optimism * 0.15 + fomo * 0.20 + newcomer * 0.30
        + intensity * 0.15 + attention * 0.15 + breadth * 0.05
    )
    retail = (
        optimism * 0.30 + fomo * 0.20 + newcomer * 0.05
        + intensity * 0.15 + attention * 0.20 + breadth * 0.10
    )
    scores = {
        "baoma": int(round(clamp(baoma))),
        "novice": int(round(clamp(novice))),
        "retail": int(round(clamp(retail))),
    }
    scores["composite"] = int(round(sum(scores.values()) / 3.0))
    return scores


def source_public_info(result: Mapping[str, object]) -> Dict[str, object]:
    return {
        "code": result.get("code"),
        "name": result.get("name"),
        "url": result.get("url"),
        "platform": result.get("platform"),
        "platformName": PLATFORM_NAMES.get(str(result.get("platform")), str(result.get("platform"))),
        "fresh": bool(result.get("fresh")),
        "coverage": {
            "rawRows": safe_int(result.get("rawRows")),
            "pageCount": safe_int(result.get("pageCount")),
            "oldestSeen": result.get("oldestSeen"),
            "newestSeen": result.get("newestSeen"),
            "capHit": result.get("capHit"),
            "chronological": bool(result.get("chronological")),
            "coverageDays": list(result.get("coverageDays") or []),
            "thirdTradingDayReached": bool(result.get("thirdTradingDayReached")),
            "freshFetchedNow": bool(result.get("freshFetchedNow")),
            "cacheAge": result.get("cacheAge"),
            "coverageStatus": result.get("coverageStatus"),
            "paginationMode": result.get("paginationMode"),
        },
    }


def sector_attention_weights(sectors: Sequence[Dict[str, object]]) -> List[float]:
    if not sectors:
        return []
    equal = 1.0 / len(sectors)
    reliability = [
        math.sqrt(
            min(1.0, float(item.get("metrics", {}).get("sourceCount", 0)) / max(1, int(item.get("expectedSourceCount") or 5)))
            * min(1.0, float(item.get("metrics", {}).get("platformCount", 0)) / len(PLATFORM_NAMES))
        )
        for item in sectors
    ]
    reliability_total = max(sum(reliability), 1e-9)
    attention = [
        max(1.0, float(item["signals"].get("attention", 50.0))) * max(0.15, quality)
        for item, quality in zip(sectors, reliability)
    ]
    total_attention = sum(attention)
    # “等权”部分也按真实覆盖质量分配；缺来源通过低权重/低置信度表达，
    # 不用中性 50 伪造一个完整板块。
    raw = [
        0.5 * quality / reliability_total + 0.5 * value / total_attention
        for quality, value in zip(reliability, attention)
    ]
    return capped_distribution(raw, cap=2.0 * equal, target=1.0)


def aggregate_sector_parents(
    sectors: Sequence[Dict[str, object]],
) -> List[Dict[str, object]]:
    """Use fixed leaf seats inside fixed parent seats.

    A hotter child, an extra platform, or a missing sibling must never acquire
    another child's vote.  Missing leaves retain a neutral seat and are exposed
    as lower coverage instead of silently donating their weight.
    """

    grouped: Dict[str, List[Dict[str, object]]] = defaultdict(list)
    expected_counts: Counter[str] = Counter()
    parent_names: Dict[str, str] = {}
    for item in sectors:
        sector_key = str(item.get("key") or "")
        parent_key = str(item.get("parentKey") or sector_key)
        parent_name = str(item.get("parentName") or item.get("name") or parent_key)
        expected_counts[parent_key] += 1
        parent_names[parent_key] = parent_name
        if bool(item.get("available")):
            grouped[parent_key].append(item)

    ordered_parent_keys = list(PARENT_SECTORS)
    ordered_parent_keys.extend(sorted(set(grouped) - set(ordered_parent_keys)))
    rows: List[Dict[str, object]] = []
    for parent_key in ordered_parent_keys:
        children = grouped.get(parent_key, [])
        expected = max(1, int(expected_counts.get(parent_key) or sum(
            1 for definition in SECTORS.values()
            if str(definition.get("parentKey") or "") == parent_key
        )))
        signals: Dict[str, float] = {}
        for signal_key in (*SIGNAL_KEYS, "panic", "heat"):
            baseline = FAIR_SIGNAL_BASELINES.get(signal_key, 50.0)
            deviation = sum(
                float(child["signals"].get(signal_key, baseline)) - baseline
                for child in children
            ) / expected
            signals[signal_key] = round1(baseline + deviation)
        rows.append({
            "key": parent_key,
            "name": parent_names.get(parent_key, PARENT_SECTORS.get(parent_key, parent_key)),
            "available": bool(children),
            "availableChildCount": len(children),
            "expectedChildCount": expected,
            "coverage": round(len(children) / expected, 6),
            "childWeight": round(1.0 / expected, 6),
            "missingChildrenNeutralised": max(0, expected - len(children)),
            "signals": signals,
        })
    return rows


