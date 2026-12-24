#!/usr/bin/env python3
"""Barometer end-to-end golden: synthetic fixture -> Python
pipeline.score_results_as_of vs Rust `baro-golden` (same path:
baro_pipeline::score_results_as_of), field-by-field diff, tol 1e-9.

Fixture is generated deterministically in-script (seeded RNG, all
308 build_source_specs sources across 4 channels / 30 sectors,
3 scoring trading days, some sources dropped/emptied, weekend +
future + spam + professional-style posts mixed in). No DB, no
upstream. Python posts carry published=datetime; the fixture file
fed to Rust carries the same instant as epoch seconds.

Usage (repo root):
  cargo build --release --offline   # in rust/
  ./venv/bin/python rust/scripts/baro_golden_compare.py
Env: RUST_BIN (default rust/target/release/fund-valuation-rs)
Exit 0 = zero diffs within tolerance.
"""
import copy, json, os, random, subprocess, sys, tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUST_BIN = Path(os.environ.get(
    "RUST_BIN", ROOT / "rust/target/release/fund-valuation-rs"))
CN = timezone(timedelta(hours=8))
AS_OF = datetime(2026, 12, 24, 16, 30, tzinfo=CN)  # Thu, trading day
DAYS = [datetime(2026, 12, d, tzinfo=CN) for d in (24, 23, 22)]
PLATFORM_NAMES = {"eastmoney": "东方财富股吧", "sina": "新浪股吧",
                  "ths": "同花顺板块社区", "taoguba": "淘股吧"}

TEXTS = [
    "今天大涨涨停了，我满仓拿住，龙头继续涨，赚钱了",
    "暴跌跌停，清仓割肉，关灯吃面，太难受了",
    "新手小白求问，能买吗？第一次开户不懂，老师求带",
    "宝妈拿闲钱定投，孩子学费要紧，稳健长期持有分红",
    "我被套了成本价很高，怎么办？回本就走，慌得很",
    "梭哈上车追涨，踏空难受，必涨翻倍起飞",
    "资金在跑路，放量下跌，破位止损卖出，风险大",
    "抄底加仓低吸，利空出尽黄金坑，看多反弹",
    "复盘投研产业链估值，基本面研报，不构成投资建议",
    "加微信进群领取资料，老师带你操作，扫码私信",
    "横盘震荡观望，量能不足，均线附近等方向",
    "主力洗盘出货，筹码松动，技术面走弱减仓",
    "普涨红盘，回暖走强，新高突破，主升行情",
    "套牢亏损血亏，爆仓退市完蛋，救命啊",
    "请教大神怎么操作，仓位多少合适，目标价多少",
    "工资存款买菜钱，房贷压力大，养老钱不能亏",
    "绝对肯定必须涨，疯了天哪，爆发连板大肉",
    "看不懂什么意思，呵呵所谓利好，就这",
    "半仓持仓做T，支撑压力位，集合竞价看量能",
    "跌不动了，反包大阳线，格局拿住继续涨",
]


def build_fixture():
    sys.path.insert(0, str(ROOT))
    from barometer import fetchers
    specs, market_keys, sector_keys = fetchers.build_source_specs()
    rng = random.Random(20261224)
    results = {}
    for idx, (key, spec) in enumerate(specs.items()):
        if idx % 17 == 5:
            continue  # dropped source: coverage loss, no fake 50
        platform = spec["platform"]
        posts = []
        if idx % 29 != 7:  # a few present-but-empty sources
            for day_i, day in enumerate(DAYS):
                for j in range(rng.randint(4, 9)):
                    when = day.replace(
                        hour=rng.randint(9, 15),
                        minute=rng.randint(0, 59),
                        second=rng.randint(0, 59))
                    text = rng.choice(TEXTS)
                    posts.append({
                        "id": f"{platform}:{idx}-{day_i}-{j}",
                        "title": f"{text} 编号{idx}x{day_i}x{j}",
                        "published": int(when.timestamp()),
                        "publishTime": when.isoformat(),
                        "comments": rng.randint(0, 80),
                        "clicks": rng.randint(0, 5000),
                        "likes": rng.randint(0, 60),
                        "sourceKey": key,
                        "sourceCode": spec.get("code", ""),
                        "source": spec.get("name", ""),
                        "platform": platform,
                        "platformName": PLATFORM_NAMES[platform],
                        # author 0 repeats: daily author cap path
                        "authorKey": f"author{rng.choice([0, 0, 1, 2, 3, 4, 5])}",
                        "kind": "comment" if platform == "ths" and j % 3 == 0 else "post",
                        "timeInherited": platform == "ths" and j % 3 == 0,
                    })
            # weekend + future noise (must be excluded identically)
            for extra_day in (datetime(2026, 12, 20, 10, tzinfo=CN),
                              AS_OF + timedelta(hours=2)):
                posts.append({
                    "id": f"{platform}:{idx}-extra-{extra_day.day}",
                    "title": f"周末消息大涨 编号{idx}extra{extra_day.day}",
                    "published": int(extra_day.timestamp()),
                    "publishTime": extra_day.isoformat(),
                    "comments": 1, "clicks": 10, "likes": 1,
                    "sourceKey": key, "sourceCode": spec.get("code", ""),
                    "source": spec.get("name", ""), "platform": platform,
                    "platformName": PLATFORM_NAMES[platform],
                    "authorKey": "author9", "kind": "post",
                    "timeInherited": False,
                })
        times = sorted(p["publishTime"] for p in posts)
        results[key] = {
            "key": key, "code": spec.get("code", ""),
            "name": spec.get("name", ""), "platform": platform,
            "url": "https://example.invalid/",
            "posts": posts, "fetchedAt": AS_OF.isoformat(),
            "fresh": True,
            "rawRows": len(posts), "pageCount": 3,
            "capHit": False,
            "chronological": platform != "ths",
            "coverageDays": sorted({t[:10] for t in times}, reverse=True),
            "thirdTradingDayReached": platform != "ths" and bool(posts),
            "freshFetchedNow": True, "cacheAge": 0,
            "cacheAgeUnit": "seconds",
            "oldestSeen": times[0] if times else None,
            "newestSeen": times[-1] if times else None,
        }
    return {"as_of_epoch": int(AS_OF.timestamp()),
            "record_type": "measured", "results": results,
            "market_keys": market_keys,
            "sector_source_keys": sector_keys}


def python_score(fixture):
    from barometer import pipeline
    results = copy.deepcopy(fixture["results"])
    for source in results.values():
        for post in source["posts"]:
            post["published"] = datetime.fromtimestamp(
                post["published"], tz=CN)
    return pipeline.score_results_as_of(
        results, fixture["market_keys"],
        fixture["sector_source_keys"], as_of=AS_OF,
        record_type=fixture["record_type"])


def rust_score(fixture):
    with tempfile.NamedTemporaryFile(
            "w", suffix=".json", delete=False,
            encoding="utf-8") as fh:
        json.dump(fixture, fh, ensure_ascii=False)
        path = fh.name
    try:
        out = subprocess.run([str(RUST_BIN), "baro-golden", path],
                             capture_output=True, text=True,
                             timeout=600)
    finally:
        os.unlink(path)
    if out.returncode != 0:
        raise SystemExit(f"rust baro-golden failed: {out.stderr[:2000]}")
    return json.loads(out.stdout)


def diff(py, rs, path, diffs, counter):
    counter[0] += 1
    if isinstance(py, bool) or isinstance(rs, bool):
        if py is not rs:
            diffs.append((path, py, rs))
    elif isinstance(py, (int, float)) and isinstance(rs, (int, float)):
        if abs(float(py) - float(rs)) > 1e-9:
            diffs.append((path, py, rs))
    elif isinstance(py, dict) and isinstance(rs, dict):
        for key in sorted(set(py) | set(rs)):
            if key not in py or key not in rs:
                diffs.append((f"{path}.{key}",
                              py.get(key, "<missing>"),
                              rs.get(key, "<missing>")))
            else:
                diff(py[key], rs[key], f"{path}.{key}", diffs, counter)
    elif isinstance(py, list) and isinstance(rs, list):
        if len(py) != len(rs):
            diffs.append((f"{path}.len", len(py), len(rs)))
        for i, (a, b) in enumerate(zip(py, rs)):
            diff(a, b, f"{path}[{i}]", diffs, counter)
    elif py != rs:
        diffs.append((path, py, rs))


def main():
    if not RUST_BIN.exists():
        raise SystemExit(f"rust binary missing: {RUST_BIN} "
                         "(cargo build --release --offline in rust/)")
    fixture = build_fixture()
    n_posts = sum(len(s["posts"]) for s in fixture["results"].values())
    py = python_score(fixture)
    rs = rust_score(fixture)
    diffs, counter = [], [0]
    diff(py, rs, "$", diffs, counter)
    print(f"sources={len(fixture['results'])} posts={n_posts} "
          f"fields_compared={counter[0]} diffs={len(diffs)}")
    print(f"python scores={py['scores']} signals={py['signals']}")
    print(f"rust   scores={rs['scores']} signals={rs['signals']}")
    for path, a, b in diffs[:50]:
        print(f"DIFF {path}: python={a!r} rust={b!r}")
    if diffs:
        raise SystemExit(1)
    print("baro golden: zero diffs within 1e-9")


if __name__ == "__main__":
    main()
