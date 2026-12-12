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
"""晴雨表采集+打分流水线（原 build_snapshot/score_results_as_of）。

与原脚本的差异仅在 I/O 边界：源缓存/论坛映射/历史经回调与入参走
SQLite（store.py），不再读写 data/*.json；社区原文文件归档不移植
（diagnostics 中 archive 计数恒 0）。至少3渠道新鲜成功才出数、
72h 缓存兜底、并发封顶等口径原样。
"""

from __future__ import annotations

import json
import math
import statistics
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Dict, Iterable, List, Mapping, Sequence, Tuple

from . import common, fetchers
from .lexicon import *  # noqa: F401,F403
from .common import *  # noqa: F401,F403
from .fetchers import *  # noqa: F401,F403
from .scoring import *  # noqa: F401,F403
from .channel_fairness_model import (
    CHANNELS as FAIR_CHANNELS,
    MODEL_VERSION as FAIRNESS_MODEL_VERSION,
    aggregate_channel_fairness,
)
from .history_engine import (
    ESTIMATED,
    MEASURED,
    build_history_meta,
    build_history_point,
    normalized_weighted_average,
    record_type_of,
    upsert_history,
)
from .sector_catalog import (
    PARENT_SECTORS,
    SECTOR_CATALOG_ID,
    SECTOR_CATALOG_VERSION,
    SECTORS,
)
from .sector_heat import calibrate_sector_heats, stabilize_sector_heats
from .trading_calendar import (
    calendar_mode,
    is_trading_day,
    latest_trading_day,
    previous_trading_days,
)


def _persist_cache(persist_cache, results) -> None:
    if persist_cache is not None:
        persist_cache(serialize_forum_cache(results))


def _persist_mappings(persist_mappings) -> None:
    if persist_mappings is not None:
        persist_mappings(dict(fetchers.SINA_BIDS), dict(fetchers.THS_CONFIG))


def channel_scores(scored: Mapping[str, object]) -> Dict[str, object]:
    """大盘社区四渠道情绪方向（channelSignals.optimism）。

    缺失渠道返回 None（中性席位只在聚合内生效，展示不冒充 50 分）。
    内部键 taoguba 对外映射为 tgb。
    """
    broad = scored.get("broad") or {}
    fairness = (broad.get("diagnostics") or {}).get("fairness") or {}
    signals = fairness.get("channelSignals") or {}
    available = {
        str(row.get("key")): bool(row.get("available"))
        for row in fairness.get("platformSummary", [])
        if isinstance(row, Mapping)
    }
    out: Dict[str, object] = {}
    for internal, external in (("eastmoney", "eastmoney"), ("sina", "sina"),
                               ("ths", "ths"), ("taoguba", "tgb")):
        value = (signals.get(internal) or {}).get("optimism")
        out[external] = (
            round(float(value), 1)
            if value is not None and available.get(internal, True) else None
        )
    return out


def prepare_history(history_input: Sequence[Mapping[str, object]] | None = None) -> List[Dict[str, object]]:
    """整理已有历史点（原 prepare_history 的过滤/迁移部分）。

    输入为 store 从 SQLite 读出的历史点；只保留真实交易日点，旧结构
    板块热度按原逻辑升级，已校准点原样保留。
    """
    history = list(history_input or [])
    upgraded: List[Dict[str, object]] = []
    for raw in history:
        if not isinstance(raw, Mapping):
            continue
        point = dict(raw)
        point.setdefault("methodology", "legacy_unspecified")
        try:
            point_day = date.fromisoformat(str(point.get("date") or ""))
        except ValueError:
            continue
        if not is_trading_day(point_day):
            continue
        sectors = [
            dict(item) for item in point.get("sectors", [])
            if isinstance(item, Mapping)
        ]
        if sectors:
            needs_heat_upgrade = any(
                item.get("relativeHeat") is None
                or not isinstance(item.get("heatModel"), Mapping)
                for item in sectors
            )
            if needs_heat_upgrade:
                calibrate_sector_heats(sectors, float(point.get("heat") or 50.0))
            point["sectors"] = sectors
        upgraded.append(point)
    return upgraded


def score_results_as_of(
    results: Mapping[str, Dict[str, object]],
    market_keys: Sequence[str],
    sector_source_keys: Mapping[str, Sequence[str]],
    *,
    as_of: datetime | None = None,
    record_type: str = MEASURED,
) -> Dict[str, object]:
    """从一份原始文本集合计算指定时点快照，不执行任何联网请求。

    所有底层分析都收到同一个 ``as_of``，未来文本会在 source_analysis 中
    被排除。缺失的来源、平台和板块只降低覆盖度，不以 50 分混入总值。
    ``record_type != measured`` 时互动累计量不参与权重或活跃度。
    """

    as_of = as_of or common.NOW
    trading_days = scoring_trading_days(as_of)
    analyses: Dict[str, Mapping[str, object] | None] = {
        key: source_analysis(source.get("posts", []), as_of, record_type)
        for key, source in results.items()
    }
    platform_calibration = build_platform_calibration(results, as_of, record_type)
    daily_calibrated_rows = build_daily_calibrated_source_rows(
        results,
        analyses,
        trading_days,
        as_of,
    )
    visible_source_keys = {
        key
        for key, analysis in analyses.items()
        if analysis is not None
    }
    visible_platforms = {
        str(results[key].get("platform") or "unknown")
        for key in visible_source_keys
    }

    sector_indices: List[Dict[str, object]] = []
    for sector_key, definition in SECTORS.items():
        keys = list(sector_source_keys.get(sector_key, []))
        posts = merge_posts(results, keys)
        analyzed = analyze_group(posts, platform_calibration, as_of, record_type)
        representatives = [
            dict(company)
            for company in definition.get("representativeCompanies", [])
            if isinstance(company, Mapping)
        ][:3]
        company_names = {
            str(company.get("code") or ""): str(company.get("name") or company.get("code") or "")
            for company in representatives
        }
        ths_communities = [
            dict(item) for item in definition.get("thsCommunities", [])
            if isinstance(item, Mapping)
        ]
        ths_codes = [str(item.get("code") or "") for item in ths_communities if item.get("code")]
        unit_names = {
            **company_names,
            **{
                str(item.get("code") or ""): str(item.get("name") or item.get("code") or "")
                for item in ths_communities
            },
        }
        channel_specs = {
            "eastmoney": {"mode": "company", "expectedUnits": list(company_names), "allowAttention": True},
            "sina": {"mode": "company", "expectedUnits": list(company_names), "allowAttention": True},
            "ths": {"mode": "sector", "expectedUnits": ths_codes, "allowAttention": False},
            "taoguba": {"mode": "company", "expectedUnits": list(company_names), "allowAttention": True},
        }
        unit_for_source: Dict[str, str] = {}
        for source_key in keys:
            if source_key not in results:
                continue
            platform = str(results[source_key].get("platform") or "")
            source_code = str(results[source_key].get("code") or "")
            if not source_code and platform in {"eastmoney", "sina", "taoguba"}:
                source_code = source_key.split(":", 1)[-1]
            expected_units = [str(item) for item in channel_specs.get(platform, {}).get("expectedUnits", [])]
            if source_code in expected_units:
                unit_for_source[source_key] = source_code
        fair = score_fair_group(
            results,
            keys,
            analyses,
            daily_calibrated_rows,
            unit_for_source,
            unit_names,
            trading_days,
            channel_specs,
        )
        diagnostics = analyzed["diagnostics"]
        fairness = fair["diagnostics"]
        formal_signals = fair["signals"]
        formal_scores = fair["scores"]
        working_sources = [
            source_public_info(results[key])
            for key in keys if key in visible_source_keys
        ]
        platform_summary = {
            str(row.get("key")): row
            for row in fairness.get("platformSummary", [])
            if isinstance(row, Mapping)
        }
        public_platforms = []
        for row in analyzed["platforms"]:
            summary = platform_summary.get(str(row.get("key")), {})
            public_platforms.append({
                **row,
                "weight": round(float(summary.get("emotionWeight") or 0.0) * 100.0, 1),
                "attentionWeight": round(float(summary.get("attentionWeight") or 0.0) * 100.0, 1),
                "targetWeight": round(float(summary.get("targetWeight") or 0.25) * 100.0, 1),
                "formalInfluence": round(float(summary.get("formalInfluence") or 0.0) * 100.0, 1),
                "formalWeightMeaning": "正式情绪/关注影响；缺失部分保留中性席位",
                "diagnosticOnlyLegacySignals": True,
            })
        sector_indices.append({
            "key": sector_key,
            "name": definition["name"],
            "parentKey": definition.get("parentKey") or sector_key,
            "parentName": definition.get("parentName") or definition["name"],
            "description": str(definition.get("description") or ""),
            "representativeCompanies": representatives,
            "catalogVersion": SECTOR_CATALOG_VERSION,
            "available": bool(fair.get("available")),
            "expectedSourceCount": len(keys),
            "scores": formal_scores,
            "signals": formal_signals,
            "heat": formal_signals["heat"],
            "direction": formal_signals["optimism"],
            "metrics": {
                "recentPosts": diagnostics["recentPosts"],
                "recent7Posts": diagnostics["recent7Posts"],
                "samplePosts": diagnostics["samplePosts"],
                "bullishRatio": diagnostics["bullishRatio"],
                "bearishRatio": diagnostics["bearishRatio"],
                "fomoRate": diagnostics["fomoRate"],
                "panicRate": diagnostics["panicRate"],
                "newcomerRate": diagnostics["newcomerRate"],
                "activityIndex": formal_signals.get("attention", 50.0),
                "estimatedDailyPosts": fair.get("metrics", {}).get("coverageAdjustedVolume") or 0.0,
                "weightedDailyPosts3d": fair.get("metrics", {}).get("coverageAdjustedVolume") or 0.0,
                "weightedVolumeLowerBound": fair.get("metrics", {}).get("weightedVolumeLowerBound") or 0.0,
                "volumeCoverage": fair.get("metrics", {}).get("volumeCoverage") or 0.0,
                "effectiveSample": fair.get("metrics", {}).get("effectiveSample") or 0.0,
                "tradingDays": [day.isoformat() for day in trading_days],
                "dailyPostCounts": diagnostics.get("dailyPostCounts", []),
                "currentTradingDayPosts": diagnostics.get("currentTradingDayPosts", 0),
                "tradingWindowPosts": diagnostics.get("tradingWindowPosts", 0),
                "uniqueAuthors24": diagnostics.get("uniqueAuthors24", 0),
                "uniqueAuthors3d": diagnostics.get("uniqueAuthors3d", 0),
                "activityLowerBoundSourceCount": diagnostics.get("activityLowerBoundSourceCount", 0),
                "sourceCount": diagnostics["sourceCount"],
                "platformCount": diagnostics["platformCount"],
                "personaEvidence": diagnostics.get("personaEvidence", {}),
                "samplingPolicy": diagnostics.get("samplingPolicy", {}),
                "attentionBaseline": diagnostics.get("attentionBaseline", {}),
                "fairness": fairness,
            },
            "platforms": public_platforms,
            "forumSources": working_sources,
            "samplePosts": analyzed["samplePosts"],
        })

    available_sectors = [item for item in sector_indices if item["available"]]
    parent_rows = aggregate_sector_parents(sector_indices)
    sector_signals: Dict[str, float] | None = None
    sector_scores: Dict[str, int] | None = None
    breadth_score: float | None = None
    if parent_rows:
        # 大类严格固定席位：缺失大类保持中性，不把票转送给仍可用的大类。
        parent_weight = 1.0 / len(parent_rows)
        sector_signals = {
            key: round1(sum(
                parent_weight * float(item["signals"][key])
                for item in parent_rows
            ))
            for key in (*SIGNAL_KEYS, "panic", "heat")
        }
        hot_parent_count = sum(
            1 for item in parent_rows if float(item["signals"]["heat"]) > 50.0
        )
        cold_parent_count = sum(
            1 for item in parent_rows if float(item["signals"]["heat"]) < 50.0
        )
        breadth_score = round1(
            50.0 + 50.0 * (hot_parent_count - cold_parent_count) / len(parent_rows)
        )
        sector_scores = score_personas(sector_signals, breadth_score)

    market_posts = merge_posts(results, market_keys)
    broad_legacy = analyze_group(market_posts, platform_calibration, as_of, record_type)
    formal_market_keys = list(market_keys)
    eastmoney_market_units = [code for code, _ in MARKET_EASTMONEY_SOURCES]
    market_channel_specs = {
        "eastmoney": {"mode": "sector", "expectedUnits": eastmoney_market_units, "allowAttention": True},
        "sina": {"mode": "sector", "expectedUnits": ["broad-market"], "allowAttention": True},
        "ths": {"mode": "sector", "expectedUnits": ["1A0001"], "allowAttention": False},
        "taoguba": {"mode": "sector", "expectedUnits": ["broad-market"], "allowAttention": True},
    }
    market_unit_for_source = {
        key: str(
            results[key].get("code")
            or (key.split(":", 1)[-1] if key.startswith("eastmoney:") else key.rsplit(":", 1)[-1])
        )
        for key in formal_market_keys if key in results
    }
    market_unit_names = {
        **{code: name for code, name in MARKET_EASTMONEY_SOURCES},
        "1A0001": "同花顺上证指数讨论",
        "broad-market": "全市场社区席位",
    }
    broad_fair = score_fair_group(
        results,
        formal_market_keys,
        analyses,
        daily_calibrated_rows,
        market_unit_for_source,
        market_unit_names,
        trading_days,
        market_channel_specs,
    )
    broad_diagnostics = dict(broad_legacy.get("diagnostics") or {})
    broad_diagnostics.update({
        "activityIndex": broad_fair["signals"].get("attention", 50.0),
        "weightedDailyPosts3d": broad_fair.get("metrics", {}).get("coverageAdjustedVolume") or 0.0,
        "fairness": broad_fair["diagnostics"],
        "thsMarketFeedFormalEmotionTargetWeight": 0.25,
        "thsMarketFeedFormalAttentionWeight": 0.0,
    })
    broad = {
        **broad_legacy,
        "available": bool(broad_fair.get("available")),
        "signals": broad_fair["signals"],
        "scores": broad_fair["scores"],
        "breadth": broad_fair["breadth"],
        "diagnostics": broad_diagnostics,
    }
    broad_available = bool(broad.get("available"))
    if not broad_available and not available_sectors:
        raise RuntimeError(f"{as_of.strftime('%Y-%m-%d')} 没有可用于评分的公开社区文本")

    market_scores: Dict[str, int] = {}
    for key in ("baoma", "novice", "retail"):
        value = (
            0.40 * float(broad["scores"][key] if broad_available else 50.0)
            + 0.50 * float(sector_scores[key] if sector_scores else 50.0)
            + 0.10 * float(breadth_score if breadth_score is not None else 50.0)
        )
        market_scores[key] = int(round(clamp(value)))
    market_scores["composite"] = int(round(sum(market_scores.values()) / 3.0))

    market_signals: Dict[str, float] = {}
    for key in (*SIGNAL_KEYS, "panic"):
        baseline = FAIR_SIGNAL_BASELINES.get(key, 50.0)
        value = (
            0.40 * float(broad["signals"].get(key, baseline) if broad_available else baseline)
            + 0.60 * float(sector_signals.get(key, baseline) if sector_signals else baseline)
        )
        market_signals[key] = round1(value)
    market_signals["breadth"] = round1(
        breadth_score if breadth_score is not None else broad.get("breadth", 50.0)
    )
    heat_value = (
        0.40 * float(broad["signals"].get("heat", 50.0) if broad_available else 50.0)
        + 0.50 * float(sector_signals.get("heat", 50.0) if sector_signals else 50.0)
        + 0.10 * float(breadth_score if breadth_score is not None else 50.0)
    )
    market_signals["heat"] = round1(heat_value)

    # 正式三类指数与市场总热度保持原口径；板块页面热度另做一次最终截面
    # 校准，把“全市场整体冷热”和“同日板块相对声量”分开后再合成。
    sector_heat_audit = calibrate_sector_heats(sector_indices, market_signals["heat"])

    sector_indices.sort(
        key=lambda item: (
            bool(item.get("metrics", {}).get("fairness", {}).get("rankEligible")),
            bool(item["available"]),
            item["scores"]["composite"],
        ),
        reverse=True,
    )
    return {
        "scores": market_scores,
        "signals": market_signals,
        "sectorIndices": sector_indices,
        "broad": broad,
        "availableSourceKeys": sorted(visible_source_keys),
        "availableSourceCount": len(visible_source_keys),
        "availablePlatformCount": len(visible_platforms),
        "availableSectorCount": len(available_sectors),
        "availableParentSectorCount": sum(bool(item.get("available")) for item in parent_rows),
        "parentSectorSummary": parent_rows,
        "availableFreshSourceCount": sum(
            1 for key in visible_source_keys if bool(results[key].get("fresh"))
        ),
        "sectorHeatAudit": sector_heat_audit,
    }


def build_snapshot(*, now: datetime | None = None, cached=None, history=None,
                   persist_cache=None, persist_mappings=None) -> Dict[str, object]:
    common.set_now(now or common.now_cn())
    market_day = scoring_market_day(common.common.NOW)
    specs, market_keys, sector_source_keys = build_source_specs()
    cached = cached or {}
    # 中断后 45 分钟内重试时直接续用刚刚成功的来源，只补失败项。
    fresh_results: Dict[str, Dict[str, object]] = {
        key: {**value, "fresh": True, "resumedFromCache": True}
        for key, value in cached.items() if key in specs and cache_is_recent(value)
    }
    failures: List[str] = []
    total_sources = len(specs)
    completed = len(fresh_results)
    print(f"需要读取 {total_sources} 个公开社区来源（4个平台）……", flush=True)
    if completed:
        print(f"已续用本轮刚完成的 {completed} 个来源，只补读取其余来源。", flush=True)

    batches = (
        ("eastmoney", 10, [spec for spec in specs.values() if spec["platform"] == "eastmoney" and spec["key"] not in fresh_results]),
        ("sina", 5, [spec for spec in specs.values() if spec["platform"] == "sina" and spec["key"] not in fresh_results]),
        ("ths", 3, [spec for spec in specs.values() if spec["platform"] == "ths" and spec["key"] not in fresh_results]),
        ("taoguba", 6, [spec for spec in specs.values() if spec["platform"] == "taoguba" and spec["key"] not in fresh_results]),
    )

    def collect_platform_batch(
        platform: str,
        worker_count: int,
        batch: Sequence[Mapping[str, object]],
    ) -> Tuple[Dict[str, Dict[str, object]], List[str]]:
        local_results: Dict[str, Dict[str, object]] = {}
        local_failures: List[str] = []
        local_completed = 0
        if not batch:
            return local_results, local_failures
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            jobs = {pool.submit(fetch_source, spec): spec for spec in batch}
            for future in as_completed(jobs):
                spec = jobs[future]
                local_completed += 1
                try:
                    result = future.result()
                    if platform == "taoguba":
                        result = accumulate_taoguba_snapshots(
                            result,
                            cached.get(str(spec["key"])) if isinstance(cached, Mapping) else None,
                        )
                    local_results[str(spec["key"])] = result
                except Exception as exc:
                    local_failures.append(f"{spec['name']}[{spec['platform']}]: {exc}")
                print(
                    f"{PLATFORM_NAMES.get(platform, platform)} {local_completed}/{len(batch)}",
                    flush=True,
                )
                if platform == "ths":
                    _persist_mappings(persist_mappings)
        return local_results, local_failures

    # 四个站点互不依赖：各站仍遵守自己的低并发上限，但不再串行等待。
    # 这样不会增加任何单站压力，日常总耗时约等于最慢平台而非四者相加。
    with ThreadPoolExecutor(max_workers=len(batches)) as platform_pool:
        platform_jobs = {
            platform_pool.submit(collect_platform_batch, platform, workers, batch): (platform, batch)
            for platform, workers, batch in batches
        }
        for future in as_completed(platform_jobs):
            platform, batch = platform_jobs[future]
            local_results, local_failures = future.result()
            fresh_results.update(local_results)
            failures.extend(local_failures)
            completed += len(batch)
            # 每个平台结束即落盘；某站临时变慢或进程中断时，其余完成项可续用。
            partial_cache = {
                **{key: value for key, value in cached.items() if cache_is_usable(value)},
                **fresh_results,
            }
            _persist_cache(persist_cache, partial_cache)
            _persist_mappings(persist_mappings)
            print(
                f"{PLATFORM_NAMES.get(platform, platform)}批次完成；总进度 {completed}/{total_sources}",
                flush=True,
            )

    fresh_platforms = {str(result.get("platform")) for result in fresh_results.values() if result.get("posts")}
    minimum_fresh = max(20, int(total_sources * 0.30))
    if len(fresh_results) < minimum_fresh or len(fresh_platforms) < 3:
        raise RuntimeError(
            f"新鲜社区源仅成功 {len(fresh_results)}/{total_sources}、{len(fresh_platforms)} 个平台；已保留上一次成功结果"
        )

    results = dict(fresh_results)
    cached_used = 0
    for key in specs:
        if key not in results and key in cached and cache_is_usable(cached[key]):
            results[key] = {**cached[key], "fresh": False, "staleReason": "本次读取失败，使用72小时内缓存"}
            cached_used += 1
    _persist_cache(persist_cache, results)
    _persist_mappings(persist_mappings)
    scored = score_results_as_of(
        results,
        market_keys,
        sector_source_keys,
        as_of=common.NOW,
        record_type=MEASURED,
    )
    market_scores = scored["scores"]
    market_signals = scored["signals"]
    sector_indices = scored["sectorIndices"]
    broad = scored["broad"]
    history = prepare_history(history or [])
    date_key = market_day.isoformat()
    prior_points = [
        point for point in history
        if isinstance(point, Mapping)
        and str(point.get("date") or "") < date_key
        and isinstance(point.get("sectors"), list)
    ]
    if prior_points:
        prior_point = max(prior_points, key=lambda point: str(point.get("date") or ""))
        try:
            temporal_gap_days = trading_day_gap(
                datetime.strptime(str(prior_point.get("date")), "%Y-%m-%d").date(),
                market_day,
            )
        except ValueError:
            temporal_gap_days = 1
        temporal_audit = stabilize_sector_heats(
            sector_indices,
            prior_point.get("sectors", []),
            market_signals["heat"],
            gap_days=temporal_gap_days,
        )
        scored["sectorHeatAudit"] = {
            **dict(scored.get("sectorHeatAudit") or {}),
            **temporal_audit,
        }
    archive_stats = {"added": 0, "existing": 0}  # 原文文件归档不移植
    all_sample_posts = broad["diagnostics"]["samplePosts"] + sum(
        int(item["metrics"]["samplePosts"]) for item in sector_indices
    )
    history_point = build_history_point(
        as_of=market_day,
        scores=market_scores,
        signals=market_signals,
        sectors=sector_indices,
        platform_count=int(scored["availablePlatformCount"]),
        expected_platform_count=len(PLATFORM_NAMES),
        source_count=int(scored["availableSourceCount"]),
        expected_source_count=total_sources,
        sector_count=int(scored["availableSectorCount"]),
        expected_sector_count=len(SECTORS),
        sample_posts=all_sample_posts,
        record_type=MEASURED,
        fresh_source_count=int(scored["availableFreshSourceCount"]),
        captured_at=common.NOW,
        methodology="community_text_four_channel_grassroots_three_trading_day_v3",
    )
    history = upsert_history(history, history_point)
    history_meta = build_history_meta(history, updated_at=common.NOW)
    # history_meta retrospectiveArchive not ported

    all_sector_samples: List[Dict[str, object]] = []
    for item in sector_indices:
        all_sector_samples.extend(item["samplePosts"][:2])
    community_samples = broad["samplePosts"] + all_sector_samples
    community_samples.sort(key=lambda item: str(item.get("publishTime") or ""), reverse=True)
    platform_counts = {
        platform: sum(1 for result in results.values() if result.get("platform") == platform)
        for platform in PLATFORM_NAMES
    }
    confidence = int(history_point["confidence"])
    diagnostics = {
        **broad["diagnostics"],
        "marketDate": date_key,
        "scoringTradingDays": [day.isoformat() for day in scoring_trading_days(common.NOW)],
        "tradingDayWeights": list(TRADING_DAY_WEIGHTS),
        "calendarMode": calendar_mode(market_day),
        "sectorSamplePosts": sum(int(item["metrics"]["samplePosts"]) for item in sector_indices),
        "allSamplePosts": all_sample_posts,
        "platformCount": int(scored["availablePlatformCount"]),
        "sourceCount": int(scored["availableSourceCount"]),
        "freshSourceCount": int(scored["availableFreshSourceCount"]),
        "cachedSourceCount": cached_used,
        "collectedSourceCount": len(results),
        "configuredSourceCount": total_sources,
        "availableSectorCount": int(scored["availableSectorCount"]),
        "availableParentSectorCount": int(scored["availableParentSectorCount"]),
        "configuredSectorCount": len(SECTORS),
        "configuredParentSectorCount": len(PARENT_SECTORS),
        "sectorCatalogVersion": SECTOR_CATALOG_VERSION,
        "sectorCatalogId": SECTOR_CATALOG_ID,
        "sectorSourcePlan": {
            "eastmoneyStocksPerSector": 3,
            "sinaStocksPerSector": 3,
            "taogubaStocksPerSector": 3,
            "thsCommunitiesPerSector": "1-2",
            "thsRelatedScenesDiscovered": True,
            "broadIndustryForumsUsed": False,
            "representativeCompaniesPerSector": 3,
        },
        "parentSectorSummary": scored.get("parentSectorSummary", []),
        "coverage": history_point["coverage"],
        "archiveAddedPosts": archive_stats["added"],
        "archiveExistingPosts": archive_stats["existing"],
        "sectorHeatModel": scored.get("sectorHeatAudit", {}),
        "fairnessModelVersion": FAIRNESS_MODEL_VERSION,
        "rankEligibleSectorCount": sum(
            bool(item.get("metrics", {}).get("fairness", {}).get("rankEligible"))
            for item in sector_indices
        ),
        "lowConfidenceSectorCount": sum(
            item.get("metrics", {}).get("fairness", {}).get("confidenceLabel") == "低"
            for item in sector_indices
        ),
        "companyEqualWeighting": True,
        "channelEqualWeighting": True,
        "fixedChannelTargetWeight": 0.25,
        "grassrootsStyleWeighting": True,
        "missingEvidenceNeutralised": True,
        "thsExcludedFromFormalVolume": True,
        "chronologicalCoverageSourceCount": sum(
            bool(result.get("chronological")) and bool(result.get("thirdTradingDayReached"))
            for result in results.values()
        ),
        "hotSectorCount": sum(
            1 for item in sector_indices
            if item["available"] and float(item["signals"]["heat"]) >= 50.0
        ),
    }
    return {
        "version": VERSION,
        "sectorCatalogVersion": SECTOR_CATALOG_VERSION,
        "sectorCatalogId": SECTOR_CATALOG_ID,
        "methodology": "community_text_four_channel_grassroots_three_trading_day_v3",
        "scoringModel": "four_channels_equal_then_units_equal_grassroots_50_30_20_v3",
        "marketDate": date_key,
        "updatedAt": common.NOW.isoformat(),
        "confidence": confidence,
        "scores": market_scores,
        "signals": market_signals,
        "heat": market_signals["heat"],
        "direction": market_signals["optimism"],
        "diagnostics": diagnostics,
        "community": {
            "sources": [source_public_info(results[key]) for key in market_keys if key in results],
            "samplePosts": community_samples[:12],
            "platforms": [
                {"key": key, "name": PLATFORM_NAMES[key], "sourceCount": platform_counts[key]}
                for key in PLATFORM_NAMES
            ],
        },
        "sectorIndices": sector_indices,
        "history": history,
        "historyMeta": history_meta,
        "sources": {
            "community": "东方财富股吧 · 新浪股吧 · 同花顺板块社区/关联社区 · 淘股吧公开个股讨论",
            "window": "仅最近3个A股交易日文本；先在每个渠道内部按固定单位席位聚合，再以最近50%/上一交易日30%/上两个交易日20%合成；缺失渠道或单位保持中性且不重新分权",
            "tradingCalendar": f"A股交易日历（{calendar_mode(market_day)}）；周末与休市帖子不计分，非交易日更新归属最近交易日",
            "marketFormula": "固定席位为大盘社区40% + 板块社区50% + 热度扩散面10%；细分板块在大类内等权、8个大类再等权；缺失席位保持中性并降低置信度，不把权重转送给其余来源",
            "marketPriceUsed": False,
            "rqUsed": False,
            "xueqiuUsed": False,
            "xueqiuNote": "雪球匿名自动访问受登录与官方抓取规则限制，仅保留人工核验，不自动计分",
            "platformCalibration": "每个平台、每个交易日单独做横截面校准；情绪保留70%—75%绝对文本含义，关注度只比较同平台当日分位，避免网页容量制造热度",
            "channelFairness": "东方财富、新浪、同花顺、淘股吧固定各占25%；样本数只通过n/(n+12)决定该席位向中性收缩多少，不制造额外投票权；缺失席位不转让",
            "companyFairness": "东方财富、新浪、淘股吧各自在三家典型公司内固定等权；同花顺按明确配置的板块社区固定等权，概念页和关联场景先合成同花顺这一票",
            "grassrootsVoice": "只判断表达形态，不推断用户智力或真实身份：非认证普通评论、第一人称持仓感受和口语提问保持高权重；机构/官方账号剔除，长篇投研、多股票推广和专业模板对称降权",
            "sectorHeat": "板块主热度由固定渠道的关注度与情绪温度形成，再做同日稳健横截面定位；达到渠道覆盖、有效样本和留一渠道稳定性门槛才给正式名次",
            "sectorActivity": "关注度中发帖声量占85%、独立参与广度占15%；东方财富、新浪与淘股吧的可见时序样本参与，其中淘股吧标为20条匿名页下限；同花顺热门排序流只参与文本情绪，不参与发帖量和关注度",
            "sectorCatalog": f"细分板块目录 {SECTOR_CATALOG_ID}（版本{SECTOR_CATALOG_VERSION}）：30个细分板块、8个大类，每板块展示3家唯一主归类的典型公司",
            "sectorSourcePlan": f"共配置{total_sources}个公开社区入口；每个细分板块读取三家公司的东方财富、新浪、淘股吧社区，并读取1—2个同花顺板块社区及其关联场景；所有入口先在所属渠道内合并，不会把入口数变成额外渠道票",
            "representativeCompanyNote": "典型公司仅用于解释板块边界与定位论坛，不是指数成份股或投资推荐",
        },
        "historyPoint": history_point,
        "channels": channel_scores(scored),
        "failures": failures,
    }


