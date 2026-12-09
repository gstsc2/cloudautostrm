"""稳定集号（episode_seq）分配：一次分配、永久沿用，绝不重算。

为什么需要它
------------
综艺的文件名往往只有日期和期号（`2026.10.22_第3期（上）_4K.mp4`、`11.26上.mp4`），
没有可以直接用的集号；如果每次运行都按「第N期」或日期反推，新文件进来就会让老文件
的集号漂移，已经入库的文件名跟着变。

规则（与侧车口径一致）
--------------------
1. 同一「期」的多个版本（原版/沉浸版/加更版/抢鲜版、上/下分段）共用**同一个**集号；
   —— F-149：该行为对应 `variety_episode_mode="per_period"`（默认、历史行为）；
   若配置为 `"per_file"`，则「期 + 上/下 + 版本词」各自成键、各占一个集号（每文件一集），
   原因是 Emby 把「同 SxxEyy」视为同一集的多个版本，会合并显示（见附录 CZ）；
2. 首次分配：把该作品组内的「期」按「日期 → 期号 → 上/下 → 版本词」排序后从 1 递增；
3. 集号写进 `monitor_file_records.identified_json` 的 `episode_seq` 字段（同时记一份
   `episode_key`，用来判断「新文件属于已有某期」还是「全新的一期」），之后永不重算；
4. 新文件是全新一期时取该组当前最大集号 + 1（不重排已有文件）。
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Sequence

logger = logging.getLogger(__name__)

MAX_EXCLUDE_KEYWORDS = 50
MAX_EXCLUDE_KEYWORD_LEN = 64
_RE_EXCLUDE_SPLIT = re.compile(r"[,，\r\n]+")

EPISODE_SEQ_FIELD = "episode_seq"
EPISODE_KEY_FIELD = "episode_key"

# F-149 / v2.38.3: 综艺/多版本资源的集号分配策略
VARIETY_EPISODE_MODE_PER_PERIOD = "per_period"
VARIETY_EPISODE_MODE_PER_FILE = "per_file"
VARIETY_EPISODE_MODE_SLOT = "slot"
VARIETY_EPISODE_MODE_TMDB_SEASON = "tmdb_season"
VARIETY_EPISODE_MODES = (
    VARIETY_EPISODE_MODE_PER_PERIOD,
    VARIETY_EPISODE_MODE_PER_FILE,
    VARIETY_EPISODE_MODE_SLOT,
    VARIETY_EPISODE_MODE_TMDB_SEASON,
)
DEFAULT_VARIETY_EPISODE_MODE = VARIETY_EPISODE_MODE_PER_PERIOD

# v2.38.4 (Issue #4): 综艺加更/衍生版处理策略
VARIETY_EXTRA_POLICY_SAME_SEASON = "same_season"
VARIETY_EXTRA_POLICY_SEASON00 = "season00"
VARIETY_EXTRA_POLICY_EXCLUDE = "exclude"
VARIETY_EXTRA_POLICIES = (
    VARIETY_EXTRA_POLICY_SAME_SEASON,
    VARIETY_EXTRA_POLICY_SEASON00,
    VARIETY_EXTRA_POLICY_EXCLUDE,
)
DEFAULT_VARIETY_EXTRA_POLICY = VARIETY_EXTRA_POLICY_SAME_SEASON

# 全站唯一共享综艺/分版词表（identify.py 与 guessit_fallback.py 共同引用，v2.39.11 统一单一事实来源；长词排前优先匹配）
SHARED_VARIETY_VERSION_TAGS: tuple[str, ...] = (
    "导演剪辑版",
    "还有加更版",
    "还有加更",
    "超前彩蛋版",
    "超前彩蛋",
    "未删减版",
    "无删减版",
    "未删减",
    "无删减",
    "沉浸版",
    "加更版",
    "抢先版",
    "抢鲜版",
    "剧透版",
    "陪看版",
    "衍生版",
    "会员版",
    "超前版",
    "纯享版",
    "花絮版",
    "加长版",
    "未播版",
    "舞台版",
    "加料版",
    "惊喜版",
    "彩蛋版",
    "精简版",
    "完整版",
    "直拍版",
    "先导片",
    "番外篇",
    "番外",
    "剧透",
    "陪看",
    "衍生",
    "加更",
    "彩蛋",
    "纯享",
    "直拍",
)

# 默认识别为「加更 / 衍生 / 特别篇」的关键词（正片、上/中/下、沉浸版、未删减、加长版、完整版 默认保留在正片季）
DEFAULT_VARIETY_EXTRA_KEYWORDS: tuple[str, ...] = (
    "还有加更版",
    "还有加更",
    "超前彩蛋版",
    "超前彩蛋",
    "加更版",
    "加更",
    "纯享版",
    "纯享",
    "超前企划",
    "超前版",
    "抢先版",
    "抢鲜版",
    "剧透版",
    "剧透",
    "陪看版",
    "陪看",
    "衍生版",
    "衍生",
    "会员版",
    "花絮版",
    "花絮",
    "番外篇",
    "番外",
    "特辑",
    "未播版",
    "未播",
    "彩蛋版",
    "彩蛋",
    "加料版",
    "惊喜版",
    "舞台版",
    "精简版",
    "先导片",
)


def normalize_variety_extra_policy(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in VARIETY_EXTRA_POLICIES else DEFAULT_VARIETY_EXTRA_POLICY


def normalize_variety_extra_keywords(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.replace("，", ",").replace("\n", ",").split(",")]
    elif isinstance(raw, (list, tuple, set)):
        parts = [str(p or "").strip() for p in raw]
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for p in parts:
        if not p or len(p) > 40:
            continue
        low = p.lower()
        if low not in seen:
            seen.add(low)
            out.append(p)
    return out[:30]


def is_variety_extra_file(
    name: str,
    *,
    version_tag: str = "",
    extra_keywords: list[str] | tuple[str, ...] | None = None,
) -> tuple[bool, str]:
    """判断综艺文件是否属于「加更 / 衍生 / 特别篇」版本，返回 (命中, 命中关键词)。"""
    keywords = list(DEFAULT_VARIETY_EXTRA_KEYWORDS)
    for kw in normalize_variety_extra_keywords(extra_keywords):
        if kw not in keywords:
            keywords.append(kw)
    vtag = str(version_tag or "").strip()
    fname = str(name or "").strip()
    vtag_low = vtag.lower()
    fname_low = fname.lower()
    for kw in keywords:
        kl = kw.lower()
        if vtag and (vtag_low == kl or kl in vtag_low):
            return True, kw
    for kw in keywords:
        if kw.lower() in fname_low:
            return True, kw
    return False, ""

# 排序用：上/中/下 依次，无分段排最后（同一期先出「上」再出「下」）
PART_RANK = {"上": 0, "中": 1, "下": 2}
VERSION_RANK = {
    "": 0,
    "先导片": 0,
    "沉浸版": 1,
    "抢先版": 2,
    "抢鲜版": 2,
    "加更版": 3,
    "加更": 3,
    "还有加更版": 4,
    "还有加更": 4,
    "超前彩蛋版": 5,
    "超前彩蛋": 5,
    "彩蛋版": 6,
    "彩蛋": 6,
    "未删减": 7,
    "加长版": 8,
}

# v2.38.3 Emby 综艺槽位偏移表（期号 × 100 + 档位偏移，确保乱序补全零漂移且数值序即展示序）
_SLOT_GROUP_50 = {
    "纯享版": 50,
    "纯享": 50,
    "会员版": 51,
    "超前版": 52,
    "未删减": 53,
    "未删减版": 53,
    "无删减": 53,
    "无删减版": 53,
    "加长版": 54,
    "完整版": 55,
    "导演剪辑版": 56,
    "超前彩蛋版": 58,
    "超前彩蛋": 58,
}
_SLOT_GROUP_60 = {
    "未播版": 60,
    "舞台版": 61,
    "直拍版": 61,
    "直拍": 61,
    "加料版": 62,
    "惊喜版": 63,
    "彩蛋版": 64,
    "彩蛋": 64,
    "精简版": 65,
    "剧透版": 66,
    "剧透": 66,
    "陪看版": 67,
    "陪看": 67,
    "衍生版": 68,
    "衍生": 68,
    "番外篇": 69,
    "番外": 69,
}
_SLOT_GROUP_70 = {
    "花絮版": 70,
    "先导片": 72,
    "特辑": 75,
}


def has_variety_slot_signal(state: dict[str, Any]) -> bool:
    """判断识别状态是否具备综艺槽位特征（普通电视剧如 `权力的游戏.S01E03.mkv` 返回 False，零影响）。"""
    if _to_int(state.get("period_no")) is not None:
        return True
    if _to_int(state.get("date_period")) is not None:
        return True
    if str(state.get("part") or "").strip():
        return True
    if str(state.get("version_tag") or "").strip():
        return True
    return False


def compute_variety_slot_episode(
    period_no: int | None,
    date_period: int | None = None,
    part: str = "",
    version_tag: str = "",
) -> int | None:
    """按「期号 × 100 + 档位偏移」计算 Emby 综艺稳定槽位集号。

    - 先导片 / 第 0 期（period_no == 0）：返回 1（格式化为 S01E0001，排在第 1 期之前）；
    - 常规期号（period_no > 0，如第 3 期）：
        * 正片无分段 / 上：301，中：305，下：310；
        * 沉浸版：320（无/上）、322（中）、325（下）；
        * 抢先版/抢鲜版：330（无）、331（上）、332（下）、333（中）；
        * 加更版：340（无）、341（上）、342（下）、343（中）；
        * 纯享/会员/超前/未删减/加长/完整/导演剪辑版：350–359；
        * 未播/舞台/加料/惊喜/彩蛋/精简版：360–369；
        * 花絮版/先导/特辑：370–379；
        * 其他未归类版本词兜底：380–389；
    - 纯日期无期号（如 11.26上 → date_period=1126）：按 `MMDD × 100 + 档位`（112601 / 112610）。
    """
    pno = _to_int(period_no)
    dp = _to_int(date_period)
    p = str(part or "").strip()
    v = str(version_tag or "").strip()

    # 8 位日期型期号（如 第20261022期）折算为 MMDD 槽位基数，避免超出合理集号范围
    base: int | None = None
    if pno is not None:
        if pno == 0:
            base = 0
        elif pno >= 10000:
            base = pno % 10000
        elif pno > 0:
            base = pno
    elif dp is not None and dp > 0:
        base = dp % 10000 if dp >= 10000 else dp
    elif v == "先导片":
        base = 0

    if base is None:
        return None

    # 先导片 / 第 0 期单独走 0001 / 0005 / 0010，天然排在第 1 期之前
    if base == 0 and v in ("", "先导片"):
        offset = {"": 1, "上": 1, "中": 5, "下": 10}.get(p, 1)
        return offset

    if not v:
        offset = {"": 1, "上": 1, "中": 5, "下": 10}.get(p, 1)
    elif v == "沉浸版":
        offset = {"": 20, "上": 20, "中": 22, "下": 25}.get(p, 20)
    elif v in ("抢先版", "抢鲜版"):
        offset = {"": 30, "上": 31, "下": 32, "中": 33}.get(p, 30)
    elif v in ("加更版", "加更"):
        offset = {"": 40, "上": 41, "下": 42, "中": 43}.get(p, 40)
    elif v in ("还有加更版", "还有加更"):
        offset = {"": 45, "上": 46, "下": 47, "中": 48}.get(p, 45)
    elif v in _SLOT_GROUP_50:
        offset = _SLOT_GROUP_50[v]
    elif v in _SLOT_GROUP_60:
        offset = _SLOT_GROUP_60[v]
    elif v in _SLOT_GROUP_70:
        offset = _SLOT_GROUP_70[v]
    else:
        offset = {"": 80, "上": 81, "中": 82, "下": 83}.get(p, 80)

    return base * 100 + offset


def _to_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError) as exc:
            logger.debug("episode_seq int coerce skipped for %r: %s", value, exc)
            return None


def normalize_variety_mode(value: Any) -> str:
    """把外部配置归一成受支持的策略值，非法值一律回落默认（不猜测）。"""
    text = str(value or "").strip().lower()
    return text if text in VARIETY_EPISODE_MODES else DEFAULT_VARIETY_EPISODE_MODE


def build_episode_key(state: dict[str, Any], *, mode: str = DEFAULT_VARIETY_EPISODE_MODE) -> str:
    """给「一期」起个稳定标识：期号 > 日期 > 常规集号 > 文件名。

    `mode` 为 `"per_file"` 或 `"slot"` 时，期号/日期键里额外带上「上/下」与「版本词」，
    让同一期的 上/下/沉浸/抢先/抢鲜/加更 各自成键、各自独立。
    """
    norm_mode = normalize_variety_mode(mode)
    distinct = norm_mode in (
        VARIETY_EPISODE_MODE_PER_FILE,
        VARIETY_EPISODE_MODE_SLOT,
        VARIETY_EPISODE_MODE_TMDB_SEASON,
    )
    part = str(state.get("part") or "").strip() or "-"
    version = str(state.get("version_tag") or "").strip() or "-"

    period_no = _to_int(state.get("period_no"))
    if period_no is not None:
        if distinct:
            return f"p{period_no}:{part}:{version}"
        return f"p{period_no}"
    date_period = _to_int(state.get("date_period"))
    if date_period is not None:
        if distinct:
            return f"d{date_period}:{part}:{version}"
        return f"d{date_period}"
    episode = _to_int(state.get("episode"))
    if episode is not None:
        if distinct and (part != "-" or version != "-"):
            return f"e{episode}:{part}:{version}"
        return f"e{episode}"
    return f"f{state.get('cleaned_name') or state.get('title') or ''}"


def build_sort_key(state: dict[str, Any], *, file_name: str = "") -> tuple:
    """排序键：日期 → 期号 → 上/下 → 版本词 → 文件名（保证首次分配稳定）。"""
    date_period = _to_int(state.get("date_period")) or 0
    period_no = _to_int(state.get("period_no")) or 0
    part = str(state.get("part") or "")
    version = str(state.get("version_tag") or "")
    return (
        date_period,
        period_no,
        PART_RANK.get(part, 9 if part else 8),
        VERSION_RANK.get(version, 9 if version else 8),
        str(file_name or ""),
    )


def read_persisted(identified_json: str | None) -> tuple[int | None, str]:
    """从已落库的 identified_json 里读回 (episode_seq, episode_key)。"""
    if not identified_json:
        return None, ""
    try:
        payload = json.loads(identified_json)
    except (TypeError, ValueError):
        return None, ""
    if not isinstance(payload, dict):
        return None, ""
    return _to_int(payload.get(EPISODE_SEQ_FIELD)), str(payload.get(EPISODE_KEY_FIELD) or "")


def merge_persisted(identified_json: str | None, *, seq: int, key: str) -> str:
    """把 episode_seq / episode_key 合并进 identified_json，**不动其它字段**。"""
    payload: dict[str, Any] = {}
    if identified_json:
        try:
            loaded = json.loads(identified_json)
            if isinstance(loaded, dict):
                payload = loaded
        except (TypeError, ValueError):
            payload = {}
    payload[EPISODE_SEQ_FIELD] = int(seq)
    payload[EPISODE_KEY_FIELD] = str(key)
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)


def assign_sequences(entries: list[dict[str, Any]]) -> dict[int, tuple[int, str]]:
    """给一批文件分配稳定集号。

    参数 `entries` 每项形如::

        {"file_record_id": 12, "work_key": "tv|后会友期", "episode_key": "p5",
         "sort": (20261022, 5, 2, 2, "xxx.mp4"), "seq": None, "key": ""}

    `seq`/`key` 是库里已持久化的值（没有就是 None/""）。
    返回 `{file_record_id: (episode_seq, episode_key)}`。
    """
    result: dict[int, tuple[int, str]] = {}
    groups: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        groups.setdefault(str(entry.get("work_key") or ""), []).append(entry)

    for work_key, group in groups.items():
        # 1) 已经持久化过的期 → 直接沿用（并记住该期号对应的集号）
        known: dict[str, int] = {}
        for entry in group:
            seq = _to_int(entry.get("seq"))
            key = str(entry.get("key") or "")
            if seq is None or not key:
                continue
            if key not in known or seq < known[key]:
                known[key] = seq

        # 2) 未分配过的期：按排序键依次接在后面（不重排已有文件）
        pending: dict[str, tuple] = {}
        for entry in group:
            key = str(entry.get("episode_key") or "")
            seq = _to_int(entry.get("seq"))
            if not key or (seq is not None and key in known):
                continue
            if key in known:
                continue
            sort_key = entry.get("sort") or ()
            if key not in pending or sort_key < pending[key]:
                pending[key] = sort_key

        next_seq = (max(known.values()) if known else 0) + 1
        for key in sorted(pending, key=lambda item: pending[item]):
            known[key] = next_seq
            next_seq += 1

        for entry in group:
            key = str(entry.get("episode_key") or "")
            seq = known.get(key)
            if seq is None:
                continue
            result[int(entry["file_record_id"])] = (seq, key)

    return result


def normalize_exclude_keywords(raw: list[str] | str | None) -> list[str]:
    """规范化任务级排除关键词：支持逗号/中文逗号/换行切分、去首尾空白、去重保序，上限 50 条、单条上限 64 字符。"""
    if raw is None:
        return []
    tokens: list[str] = []
    if isinstance(raw, str):
        tokens = _RE_EXCLUDE_SPLIT.split(raw)
    elif isinstance(raw, (list, tuple, set)):
        for item in raw:
            if item is None:
                continue
            tokens.extend(_RE_EXCLUDE_SPLIT.split(str(item)))
    else:
        return []

    out: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        cleaned = str(tok or "").strip()[:MAX_EXCLUDE_KEYWORD_LEN].strip()
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(cleaned)
        if len(out) >= MAX_EXCLUDE_KEYWORDS:
            break
    return out


def match_exclude_keyword(filename: str, keywords: Sequence[str] | None) -> str | None:
    """纯子串不区分大小写匹配文件名 stem（不含父目录与扩展名），命中返回命中的关键词。"""
    if not filename or not keywords:
        return None
    base = os.path.basename(str(filename).replace("\\", "/")).strip()
    if not base:
        return None
    stem, _ext = os.path.splitext(base)
    target = (stem or base).casefold()
    if not target:
        return None
    for kw in keywords:
        kw_str = str(kw or "").strip()
        if not kw_str:
            continue
        if kw_str.casefold() in target:
            return kw_str
    return None


__all__ = [
    "DEFAULT_VARIETY_EPISODE_MODE",
    "EPISODE_KEY_FIELD",
    "EPISODE_SEQ_FIELD",
    "MAX_EXCLUDE_KEYWORDS",
    "MAX_EXCLUDE_KEYWORD_LEN",
    "VARIETY_EPISODE_MODES",
    "VARIETY_EPISODE_MODE_PER_FILE",
    "VARIETY_EPISODE_MODE_PER_PERIOD",
    "VARIETY_EPISODE_MODE_SLOT",
    "VARIETY_EPISODE_MODE_TMDB_SEASON",
    "assign_sequences",
    "build_episode_key",
    "build_sort_key",
    "compute_variety_slot_episode",
    "has_variety_slot_signal",
    "match_exclude_keyword",
    "merge_persisted",
    "normalize_exclude_keywords",
    "normalize_variety_mode",
    "read_persisted",
]
