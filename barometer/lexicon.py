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
"""晴雨表词典与常量（原 update_index.py 顶部常量/词表，口径不变）。"""

from __future__ import annotations

import re
from datetime import timedelta, timezone
from typing import List, Tuple

CN_TZ = timezone(timedelta(hours=8))

VERSION = 6
LOOKBACK_DAYS = 30
TRADING_DAY_WEIGHTS: Tuple[float, float, float] = (0.50, 0.30, 0.20)
TRADING_WINDOW_SIZE = len(TRADING_DAY_WEIGHTS)
ACTIVITY_VELOCITY_WEIGHT = 0.85
ACTIVITY_BREADTH_WEIGHT = 1.0 - ACTIVITY_VELOCITY_WEIGHT
AUTHOR_DAILY_LIMIT = 3
ESTIMATED_SOURCE_DAY_LIMIT = 8
COLLECTOR_PAGE_LIMIT = 3
EASTMONEY_PAGE_SIZE = 100
SINA_PAGE_SIZE = 50
TAOGUBA_PAGE_SIZE = 20
THS_CURSOR_PAGE_LIMIT = 1


PLATFORM_NAMES = {
    "eastmoney": "东方财富股吧",
    "sina": "新浪股吧",
    "ths": "同花顺板块社区",
    "taoguba": "淘股吧",
}

MARKET_EASTMONEY_SOURCES: List[Tuple[str, str]] = [
    ("zssh000001", "上证指数吧"),
    ("zssz399001", "深证成指吧"),
    ("zssz399006", "创业板指吧"),
]

POSITIVE = {
    "跌不动": 2, "利空出尽": 3, "黄金坑": 3, "涨停": 3, "封板": 3,
    "起飞": 3, "翻倍": 3, "暴涨": 3, "大涨": 3, "普涨": 2,
    "补涨": 2, "牛市": 3, "主升": 3, "新高": 3, "突破": 3,
    "反转": 2, "反包": 3, "大阳线": 2, "走强": 2, "回暖": 1,
    "连板": 3, "大肉": 3, "吃肉": 3, "抄底": 3, "加仓": 3,
    "满仓": 3, "梭哈": 3, "上车": 3, "买入": 3, "看多": 3,
    "利好": 3, "低吸": 3, "龙头": 3, "必涨": 3, "赚钱": 3,
    "发财": 3, "洗盘": 2, "看好": 1, "上涨": 1, "反弹": 1,
    "机会": 1, "强势": 1, "拿住": 1, "格局": 1, "回本": 1,
    "红盘": 1, "稳了": 1, "继续涨": 1, "牛股": 2,
}

NEGATIVE = {
    "看不出来资金在跑路": -3, "看不出资金在跑路": -3,
    "资金正在跑路": -3, "资金在跑路": -3,
    "不要盲目加仓": -2, "别盲目加仓": -2, "卖出当前标的": -3,
    "卖出当前股票": -3, "卖出这只股票": -3, "突破不了": -2,
    "没有龙头": -2, "放量下杀": -3, "放量下跌": -3,
    "资金跑路": -3, "不要加仓": -2, "盲目加仓": -2,
    "不建议追涨": -2, "不要追高": -2, "不能追高": -2, "谨慎追高": -1,
    "避免追高": -2, "关灯吃面": -3, "杀猪盘": -3, "跌停": -3,
    "暴跌": -3, "崩盘": -3, "清仓": -3, "割肉": -3, "爆仓": -3,
    "退市": -3, "完蛋": -3, "血亏": -3, "大面": -3, "跑路": -3,
    "诈骗": -3, "套死": -3, "腰斩": -3, "大跌": -2, "下跌": -2,
    "看空": -2, "利空": -2, "逃命": -2, "砸盘": -2, "出货": -2,
    "套牢": -2, "被套": -2, "亏损": -2, "亏死": -2, "垃圾": -2,
    "骗子": -2, "减仓": -2, "撤退": -2, "风险": -2, "破位": -2,
    "跳水": -2, "阴跌": -2, "熊市": -2, "不涨": -1, "不行": -1,
    "弱势": -1, "难受": -1, "担心": -1, "瑟瑟": -1, "寻底": -1,
    "走下坡": -1, "天天跌": -2, "只会跌": -2, "一直跌": -2,
    "下杀": -2, "跌破": -2, "止损": -2, "卖出": -2,
}

FOMO_WORDS = (
    "梭哈", "满仓", "上车", "追涨", "追高", "踏空", "涨停", "翻倍",
    "起飞", "冲进去", "冲", "抢筹", "加仓", "最后机会", "来不及",
    "错过", "龙头", "必涨", "抄底", "低吸", "拿住", "格局", "抢跑",
)
PANIC_WORDS = (
    "资金在跑路", "资金跑路",
    "割肉", "清仓", "跌停", "崩", "完了", "完蛋", "跑路", "逃命",
    "套死", "爆仓", "救命", "血亏", "腰斩", "关灯吃面", "大跌",
    "暴跌", "亏死", "退市", "瀑布", "踩踏",
)
NEWCOMER_WORDS = (
    "小白", "新手", "新人", "求问", "请教", "能买吗", "还能买吗",
    "怎么走", "怎么办", "怎么操作", "如何", "开户", "不懂", "求带",
    "求解", "什么是", "懂的说说", "老师", "第一次", "哪位知道",
    "能不能买", "可以买吗", "目标价", "成本价", "解套", "仓位多少",
    "现在进", "能上车吗", "该卖吗", "该买吗",
)
QUESTION_WORDS = (
    "买", "卖", "仓", "成本", "解套", "进场", "上车", "目标", "走势",
    "操作", "持有", "补仓", "止损", "怎么办", "怎么走",
)
INTENSE_WORDS = (
    "绝对", "肯定", "必须", "完蛋", "必涨", "必跌", "疯了", "天哪",
    "卧槽", "梭哈", "暴涨", "暴跌", "涨停", "跌停", "翻倍", "崩盘",
    "救命", "全线", "普涨", "大涨", "大跌", "爆发",
)
SPAM_WORDS = (
    "加微信", "加薇", "进群", "加群", "电话", "领取资料", "老师带",
    "带你操作", "免费领取", "开户链接", "彩票", "广告合作", "私信领取",
    "扫码", "公众号", "扣666", "扣888", "扣999", "课程报名",
)
MARKETING_WORDS = (
    "点赞关注", "点赞", "关注我", "关注", "盘中操作", "今日上车",
    "带大家", "挑战翻倍", "粉丝", "直播", "花姐", "老师", "私信",
)
MARKETING_CALLS = ("点赞关注", "关注我", "盘中操作", "今日上车", "带大家", "私信", "评论区")
SKEPTICAL_MARKERS = ("就是个名", "徒有虚名", "名不副实", "所谓", "呵呵", "就这")
UNCERTAINTY_MARKERS = ("看不懂", "不明白", "怎么理解", "什么意思", "说不清")
AUTHOR_BLOCK_WORDS = (
    "官方", "基金", "ETF", "证券", "投顾", "首席", "研究", "研报",
    "财经", "情报", "机构", "数据宝", "交易所", "智库", "媒体",
    "荐股", "带单", "财富号",
)
LOW_INFORMATION = {
    "转发", "签到", "打卡", "路过", "哈哈", "呵呵", "早上好", "早安",
    "晚安", "谢谢", "收到", "支持", "牛", "赞", "666", "888",
}
NEGATION_WORDS = ("不", "没", "没有", "别", "莫", "勿", "避免", "不能", "不要", "谨慎")
NEGATION_SUFFIXES = ("不了", "不成", "失败", "无望")
CAUTION_PREFIXES = ("盲目", "冲动", "随便")

# 三类指数目前仍使用同一市场语料的三套透明权重。以下规则只生成互斥的
# “行为语料证据”和遮蔽证据词后的候选方向分，未通过人工标注验证前不会
# 替换正式宝妈/小白/散户指数。宝妈在这里仅指家庭稳健型表达，不推断身份。
HOUSEHOLD_EXPLICIT_RE = re.compile(
    r"宝妈|宝宝|孩子|小孩|奶粉|学费|家庭|家里|生活费|买菜|房贷|车贷|"
    r"老公|老婆|母婴|养老|退休|工资|存款|闲钱|攒钱"
)
HOUSEHOLD_CAUTIOUS_RE = re.compile(
    r"稳健|长期持有|长线|分红|股息|定投|价值投资|拿着不动|不折腾|"
    r"低风险|保本|每个月|每月投入|闲钱投资|养老钱"
)
NOVICE_EVIDENCE_RE = re.compile(
    r"新手|小白|第一次|刚入市|刚开户|不懂|求教|请教|请问|老师|大神|"
    r"怎么|如何|为什么|为何|怎么办|能买吗|能不能买|该不该|要不要|"
    r"多少买|怎么看|啥意思|什么意思|解套吗|补仓吗|卖吗"
)
NOVICE_MARKET_CONTEXT_RE = re.compile(
    r"股票|个股|板块|仓位|成本|均线|分红|除权|涨停|跌停|买|卖|补仓|解套"
)
RETAIL_ACTION_RE = re.compile(
    r"买入|卖出|加仓|减仓|补仓|清仓|满仓|半仓|持仓|仓位|成本|做T|"
    r"止损|止盈|抄底|追涨|套牢|解套|看多|看空|突破|支撑|压力|量能|"
    r"均线|主力|庄家|洗盘|出货|筹码|技术面|基本面|龙虎榜|集合竞价|"
    r"涨停|跌停|龙头|资金流|换仓"
)
GRASSROOTS_VOICE_RE = re.compile(
    r"我|咱|兄弟|老师|求问|请教|怎么办|能买吗|能卖吗|该买吗|该卖吗|"
    r"套了|被套|成本|回本|解套|求安慰|梭哈|满仓|加仓|补仓|减仓|"
    r"卖飞|踏空|割肉|拿不住|上车|下车|明天|今天|救命|慌|难受|"
    r"第一次|小白|新手|看不懂|不懂"
)
PROFESSIONAL_STYLE_RE = re.compile(
    r"复盘|投研|研究框架|产业链|估值|基本面|研报|投资策略|策略报告|"
    r"主线梳理|逻辑梳理|不构成投资建议|盘前策略|盘后策略|机构观点|"
    r"核心标的|建议关注|免责声明"
)
PERSONA_EVIDENCE_KEYS = ("baoma", "novice", "retail")
SIGNAL_KEYS = ("optimism", "fomo", "newcomer", "intensity", "attention")
ABSOLUTE_SIGNAL_WEIGHT = {
    "optimism": 0.75,
    "fomo": 0.75,
    "newcomer": 0.70,
    "intensity": 0.75,
    "attention": 0.50,
}

