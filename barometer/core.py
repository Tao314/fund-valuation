"""晴雨表门面：原 update_index 单体的等价命名空间（供移植测试/调用方）。

实现已拆分到 lexicon/common/fetchers/scoring/pipeline；此处汇总导出，
名字与原 update_index 一致。
"""
from .lexicon import *  # noqa: F401,F403
from .common import *  # noqa: F401,F403
from .fetchers import *  # noqa: F401,F403
from .scoring import *  # noqa: F401,F403
from .pipeline import *  # noqa: F401,F403
from . import common, fetchers, pipeline, scoring  # noqa: F401
from .common import NOW, now_cn, set_now  # noqa: F401
from .pipeline import build_snapshot, channel_scores, prepare_history, score_results_as_of  # noqa: F401
