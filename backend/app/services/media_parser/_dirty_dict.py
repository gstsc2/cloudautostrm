"""v3.1.0 (Batch 3 · B-1): 影视识别资源脏词字典（民间画质词、国漫/短剧/韩综压制组与网盘引流噪声）。

L0 红队 [P1-3] 防腰斩硬守卫：
1. `60帧高码` / `臻彩MAX` / `HQ高码` / `帧享4K` 等仅以整词形态进入噪声集，严禁将裸 `60` / `MAX` / `HQ` / `Vivid` 放入强停机集；
2. `幻想乐园` / `追新番` / `幻樱` / `织梦` / `天月` 等易与正片撞词的发布组名仅在括号内且括号外仍有非空标题词时剥离；
3. `全集` / `未删减版` 绝不在提取 `is_pack` / `edit_version` / `edition` 之前预剥离，仅在标题单遍提取阶段作为噪声词跳过。
"""

from __future__ import annotations

from functools import lru_cache
import re

from app.services import community_rules_bundle

# 1. 民间画质与流媒体营销整词（单遍 Token 提取阶段 & 目录清洗阶段跳过；均为整词小写）
DIRTY_QUALITY_MARKETING_TOKENS: frozenset[str] = frozenset(
    {
        "帧享",
        "帧享4k",
        "帧享影音",
        "臻彩",
        "臻彩视听",
        "臻彩max",
        "4k臻彩",
        "4k臻彩max",
        "菁彩hdr",
        "高码4k",
        "超清4k",
        "hq高码",
        "60帧高码",
        "120帧高码",
        "极速高码",
        "原盘高码",
        "高码率",
        "高码",
        "杜比音效",
        "杜比视听",
        "空间音频",
        "环绕立体声",
        "臻享音质",
        "帧绮映画", "帧绮映画max", "奇异果4k", "帧享超高清", "帧享酷喵版", "酷喵4k", "真彩4k",
        "4k臻彩视听", "杜比臻彩", "菁彩影像", "菁彩声", "菁彩视听", "4k菁彩", "hdrvivid", "audiovivid",
        "4k60帧", "4k120帧", "60帧", "120帧", "60fps高帧率", "高帧率", "60帧高码率", "4k高码",
        "高码率版", "高码版", "杜比视界4k", "4k修复版", "央视4k修复版", "ai修复", "ai超分",
        "杜比全景声", "全景声", "奇异果臻彩", "奇异果臻彩4k",
        "真4k", "120fps", "蓝光原盘", "蓝光原盘重编码", "国粤双语", "特效中字", "双语硬字幕",
        "imax增强版", "增强版", "未删减完整珍藏版", "完整珍藏版", "tvb翡翠台粤语版", "无水印", "无水印高码",
    }
)

# 2. 短剧 / 网盘防封引流噪声整词（绝不含裸 `年番` / `全集` / `未删减版` 预剥破坏，仅在标题词过滤阶段生效）
DIRTY_SPAM_NOISE_TOKENS: frozenset[str] = frozenset(
    {
        "热门爽剧",
        "完结短剧",
        "全集未删减版",
        "一口气看完",
        "防和谐珍藏",
        "保存后改后缀",
        "拿走吱一声",
        "仅限港澳台地区",
        "仅限港澳台",
        "网盘自存", "防和谐", "防失联", "\u514d\u8d39分享", "无偿分享", "资源分享", "改后缀为mp4", "去掉后缀",
        "解压观看", "更多资源", "夸克自存", "夸克资源", "竖屏短剧", "横屏短剧", "抖音短剧", "快手短剧",
        "红果短剧", "小程序短剧", "爆款短剧", "爽剧合集", "短剧合集", "热门短剧",
        "竖屏微短剧", "横屏微短剧", "微短剧", "短剧全集", "\u514d\u8d39分享禁商用",
    }
)

# 合并后的扩展中文/复合噪声整词表（供 video_channel / info_path / learned_aliases 共享）
DIRTY_CJK_NOISE_TOKENS: frozenset[str] = DIRTY_QUALITY_MARKETING_TOKENS | DIRTY_SPAM_NOISE_TOKENS

RE_PACK_COUNT = re.compile(r"全\s*\d+\s*集")
RE_POST_SE_YEAR = re.compile(r"[\s._-]+(19[2-9]\d|20[0-3]\d)(?=$|[\s._-])")
# 仅匹配完整的画质词串。长词优先，原子组避免重叠词在长串中反复回溯。
RE_QUALITY_CHAIN = re.compile(
    r"(?:^|(?<=[.\s_-]))(?>" + "|".join(map(re.escape, sorted(DIRTY_QUALITY_MARKETING_TOKENS, key=len, reverse=True)))
    + r")+(?=$|[.\s_-])", re.I,
)
_ACCOUNT = r"[^\s._\-/：:【】\[\]()（）]{1,32}"
_SOCIAL_TAG = (
    r"(?:豆瓣(?:\d(?:\.\d)?分?|Top\s*\d+|高分|精选)|"
    r"(?:小红书|抖音|B站|哔哩哔哩|快手|贴吧|豆瓣|电报|闲鱼|(?:PT)?论坛|个人号)"
    rf"(?:@{_ACCOUNT}|UP主?(?:合集|分享)?|自压|自存(?:防丢)?)?|"
    r"(?:影视)?搬运(?:社|组)?|(?:请勿|禁止)?倒卖|自取|热播(?:精选)?|搜[\u4e00-\u9fffA-Za-z0-9]{1,20}社)"
)
RE_SOCIAL_PREFIX = re.compile(
    rf"^(?:(?:更多资源关注防失联|免费分享(?:防失联)?|防失联|(?:更多资源)?(?:请?关注)?公众号[_:：\s-]*+{_ACCOUNT}|"
    rf"(?:vx|wx)\d+|微[信v]{_ACCOUNT})[.\s_-]+|(?:(?>{_SOCIAL_TAG})[.\s_-]*)+(?<=[.\s_-]))", re.I,
)
_RE_PROMO_TAG = re.compile(
    r"防失联|更多资源|公众号|关注|夸克|百度|网盘|无水印|禁商用|勿商用|分享|微信|频道|电报|闲鱼|"
    r"^(?:自压|影库|蓝光阁|4K珍藏版?)$|"
    rf"^(?:(?>{_SOCIAL_TAG})[ _-]*)+$|"
    r"(?<![a-z0-9])(?:115|vx|wx|tg)(?![a-z])",
    re.I,
)


def is_promo_tag(tag: str) -> bool:
    return tag.lower() in DIRTY_SPAM_NOISE_TOKENS or bool(_RE_PROMO_TAG.search(tag))


@lru_cache(maxsize=8)
def _filename_patterns(
    prefixes: tuple[str, ...], noise: frozenset[str],
) -> tuple[re.Pattern[str] | None, re.Pattern[str] | None]:
    """按不可变词表缓存，热切换或回滚不沿用旧规则。"""
    leads = [
        re.escape(p) + ("" if p.endswith(("]", "】", ")", "）")) else r"(?=[\s._:：\-])")
        for p in sorted(prefixes, key=len, reverse=True) if p
    ]
    # 词组内允许文件名分隔符互换，逐段转义，分隔符不参与回溯。
    tokens = []
    for term in sorted(noise, key=len, reverse=True):
        if term.isdecimal():
            continue
        parts = re.split(r"[\s._-]+", term)
        if all(parts):
            tokens.append(r"[\s._-]++".join(map(re.escape, parts)))
    prefix = re.compile(r"^(?:(" + "|".join(leads) + r")[\s._:：-]*+)++", re.I) if leads else None
    token = re.compile(
        r"(?:^|(?<=[\s._\[【(（-]))(?:" + "|".join(tokens) + r")(?=$|[\s._\]】)）-])", re.I,
    ) if tokens else None
    return prefix, token


def strip_community_filename_tags(text: str) -> str:
    """技术信息提取后仅清理完整标签，保留与片名同名的唯一候选。"""
    rules = community_rules_bundle.get_compiled_community_rules()
    prefix, token = _filename_patterns(rules.title_prefixes, rules.noise_tokens)
    if prefix and (match := prefix.match(text)):
        # 连续前缀只检查一次剩余标题。若只剩年份/集号，最后一段本身可能就是片名。
        rest = text[match.end():]
        if has_substantive_outside_title(text, *match.span()) or re.match(
            r"[a-z0-9]+[.\s_-]+[（(]?(?:19|20)\d{2}(?!\d)", rest, re.I,
        ):
            text = rest
        else:
            text = text[match.start(1):]
    if token:
        cleaned, count = token.subn(" ", text)
        if count:
            cleaned = re.sub(r"\[\s*\]|【\s*】|\(\s*\)|（\s*）", " ", cleaned).strip(" ._-")
            if has_substantive_outside_title(cleaned, 0, 0):
                return cleaned
    return text


def is_release_tag(tag: str) -> bool:
    return is_promo_tag(tag) or tag.endswith((
        "压制", "压制组", "搬运", "自存", "自压", "发布", "发布组", "分享", "整理", "影库", "论坛", "个人号", "蓝光阁",
    ))


_BRACKET_BODY = r"[^\[\]【】()（）]*"
RE_INNER_BRACKET = re.compile(
    rf"\[{_BRACKET_BODY}\]|【{_BRACKET_BODY}】|\({_BRACKET_BODY}\)|（{_BRACKET_BODY}）"
)


def strip_bracket_promos(text: str) -> str:
    """在防和谐清洗吞掉 @ 之前，自内向外剥离水印，保留片名、年份和集号括号。"""
    def peel(match: re.Match[str]) -> str:
        inner = match[0][1:-1].strip(" ._-")
        return " " if not inner or is_promo_tag(inner) else match[0]

    work = text
    for _ in range(6):
        peeled = RE_INNER_BRACKET.sub(peel, work)
        if peeled == work:
            break
        work = peeled
    if work != text and has_substantive_outside_title(work, 0, 0):
        return work.strip(" ._-")
    return text


# 3. 明确无歧义的字幕组/压制组标识（仅用于括号内容判定）
_BASE_BRACKET_GROUPS: frozenset[str] = frozenset(
    {
        "gm-team",
        "lolihouse",
        "sakurato",
        "sweetsub",
        "喵萌奶茶屋",
        "诸神字幕组",
        "北宇治字幕组",
        "动漫国",
        "猎户不鸽",
        "女汉子字幕组",
        "凤凰天使tsks",
        "tsks",
        "弯弯字幕组",
        "猪猪日剧",
        "baha",
        "仅限港澳台地区",
        "仅限港澳台",
    }
)

# v3.2.0：实证补强（日番/日韩美剧字幕组 + PT 官组；极短易撞词不入此集）
_PATCH_BRACKET_GROUPS: frozenset[str] = frozenset(
    {
        "vcb-studio", "vcb-s", "lilith-raws", "nc-raws", "skymoon-raws", "ank-raws", "philosophy-raws",
        "beatrice-raws", "kawaiika-raws", "erai-raws", "deadmau-raws", "emtp-raws", "irizaraws", "saio-raws",
        "snow-raws", "suzuya-raws", "zero-raws", "nekomoe kissaten", "subsplease", "moozzi2", "mingy",
        "mingysub", "7³acg", "千夏字幕组", "动漫国字幕组", "桜都字幕组", "樱都字幕组", "极影字幕社", "澄空学园",
        "雪飘工作室", "悠哈璃羽字幕社", "漫猫字幕组", "漫猫字幕社", "爱恋字幕社", "轻之国度", "轻之国度字幕组",
        "萌番组", "幻樱字幕组", "❀拨雪寻春❀", "拨雪寻春", "霜庭云花sub", "猎户手抄部", "猎户发布组", "氢气烤肉架",
        "云歌字幕组", "萌樱字幕组", "华盟字幕社", "天香字幕社", "风之圣殿字幕组", "恶魔岛字幕组", "枫叶字幕组",
        "星空字幕组", "fix字幕侠", "subpig", "猪猪字幕组", "韩迷字幕组", "人人影视", "yyets", "伊甸园字幕组",
        "破烂熊", "破烂熊字幕组", "擦枪字幕组", "幻月字幕组", "小玩剧字幕组", "霸王龙压制组", "亿万同人字幕组",
        "银色子弹字幕组",
    }
)
PT_RELEASE_GROUPS: frozenset[str] = frozenset(
    {
        "chd", "wiki", "ttg", "pthome", "m-team",
        "ourtv", "ourbits", "cmct", "cmctv", "frds", "hdsweb", "hdsky", "hhweb", "adweb",
        "audies", "zmweb", "blacktv", "hdchina", "hdhome", "mteam", "keepfriends", "pter", "pterweb", "chdbits",
        "chdweb", "ubits", "ubweb", "hares", "haresweb", "hiveweb", "yingweb", "frogweb", "pigonf", "pigohd",
        "beita", "btschool", "carpt", "tjupt", "framestor", "ctrlhd", "epsilon", "mytvsuper", "b-global",
    }
)
UNAMBIGUOUS_BRACKET_GROUPS: frozenset[str] = _BASE_BRACKET_GROUPS | _PATCH_BRACKET_GROUPS | PT_RELEASE_GROUPS
# 复合块子串匹配仅用于原有组 + 含「字幕」的中文组，避免 pter/hares 等短词误撞
_SUBSTR_BRACKET_GROUPS: frozenset[str] = _BASE_BRACKET_GROUPS | frozenset(
    g for g in _PATCH_BRACKET_GROUPS if "字幕" in g
)

# 4. 红队 [P1-3] 条件型括号压制组：可能与作品名重合，仅当括号外仍有非空非纯标点标题词时才剥离
CONDITIONAL_BRACKET_GROUPS: frozenset[str] = frozenset(
    {
        "幻想乐园",
        "追新番",
        "幻樱",
        "织梦",
        "天月",
        "ani",
        "千夏", "澄空", "雪飘", "极影", "漫猫", "爱恋", "悠哈", "风灵", "新酱", "熊猫", "星光", "风车",
        "viu", "ngb", "max", "ade",
    }
)

# 扩展的番剧/韩综字幕组子串提示（用于 anime_channel 首段识别）
EXTRA_ANIME_SUBGROUP_HINTS: tuple[str, ...] = (
    "喵萌奶茶屋",
    "诸神字幕组",
    "北宇治字幕组",
    "动漫国",
    "猎户不鸽",
    "幻樱",
    "织梦",
    "天月",
    "女汉子字幕组",
    "凤凰天使",
    "tsks",
    "幻想乐园",
    "弯弯字幕组",
    "追新番",
    "猪猪日剧",
    "sweetsub",
    "sakurato",
    "lolihouse",
    "gm-team",
)

# 匹配括号外是否仍有实质标题内容（排除纯空白、纯分隔符、纯集号/年份与纯画质/编码技术词）
_RE_SUBSTANTIVE_OUTSIDE = re.compile(r"[\u4e00-\u9fffA-Za-z]")
_RE_OUTSIDE_EXPLICIT_EP = re.compile(
    r"(?<![A-Za-z0-9\u4e00-\u9fff])(?:"
    r"s\d{1,2}e\d{1,4}(?:[\s._\-~]+e?\d{1,4})?|"
    r"ep?\d{1,4}(?:[\s._\-~]+ep?\d{1,4})?"
    r")(?![A-Za-z0-9\u4e00-\u9fff])"
    r"|第\s*[0-9一二两三四五六七八九十百零〇]{1,4}\s*[集话話期]"
    r"|(?<=\S)\s+-\s*\d{1,4}(?:v\d)?(?![A-Za-z0-9\u4e00-\u9fff])",
    re.I,
)
_RE_OUTSIDE_BRACKET_YEAR = re.compile(r"[\(\[（【]\s*(?:19|20)\d{2}\s*[\)\]）】]")
_RE_OUTSIDE_TECH_OR_MARKER = re.compile(
    r"(?<![A-Za-z0-9\u4e00-\u9fff])(?:"
    r"web[\s._\-]?dl|web[\s._\-]?rip|blu[\s._\-]?ray|bd[\s._\-]?rip|hd[\s._\-]?rip|dvd[\s._\-]?rip|"
    r"dts[\s._\-]?hd(?:[\s._\-]?ma)?|true[\s._\-]?hd|ddp[\s._\-]?\d(?:\.\d)?|dd[\s._\-]?\d(?:\.\d)?|"
    r"ac[\s._\-]?3|e[\s._\-]?ac[\s._\-]?3|h[\s._\-]?26[45]|x26[45]|hevc|avc|av1|vp9|"
    r"hdr10\+?|hdr|hlg|sdr|dovi|dv|atmos|flac|aac|opus|mp3|remux|hdtv|bdmv|"
    r"\d{3,4}[pi]|4k|8k|uhd|fhd|hd|10bit|8bit|\d{2,3}fps|s\d{1,2}|"
    r"v\d|mkv|mp4|avi|mov|wmv|flv|ts|m2ts|iso|rmvb|chs|cht|big5|gb|sub|srt|ass"
    r")(?![A-Za-z0-9\u4e00-\u9fff])",
    re.I,
)
_RE_OUTSIDE_CN_MARKER = re.compile(
    r"(?:第\s*[0-9一二两三四五六七八九十百零〇]{1,4}\s*[季集话話期]|全\s*\d{1,4}\s*[集话話期]|全集|完结|完結|"
    r"更(?:新)?至\s*\d{1,4}\s*[集话話期]?|未删减版?|国语|粤语|中字|简繁|双语|双字|内封|内嵌|外挂|无水印|"
    r"高码率?|超清|蓝光|原盘|帧享(?:4k|影音)?|臻彩(?:视听|max)?)",
    re.I,
)


def has_substantive_outside_title(src: str, span_start: int, span_end: int) -> bool:
    """判断剔除当前括号片段后，外部是否仍保留非空实质标题词（闭合 [P0-1] / [P1-3] / [P1-R1]）。"""
    outside = f"{src[:span_start]} {src[span_end:]}".strip(" ._-\t[]【】()（）")
    if not outside:
        return False
    has_bracket_year = bool(_RE_OUTSIDE_BRACKET_YEAR.search(outside))
    no_other_brackets = re.sub(r"\[[^\]]*\]|【[^】]*】|\([^)]*\)|（[^）]*）", " ", outside)
    has_explicit_ep = bool(_RE_OUTSIDE_EXPLICIT_EP.search(no_other_brackets))
    stripped = _RE_OUTSIDE_EXPLICIT_EP.sub(" ", no_other_brackets)
    stripped = RE_QUALITY_CHAIN.sub(" ", stripped)
    stripped = _RE_OUTSIDE_CN_MARKER.sub(" ", stripped)
    stripped = _RE_OUTSIDE_TECH_OR_MARKER.sub(" ", stripped)
    tokens = [t for t in re.split(r"[\s._\-+/\\|·•,，。!！?？:：;；~～]+", stripped) if t]
    if not tokens:
        return False
    num_tokens: list[str] = []
    for tok in tokens:
        if tok.lower() in DIRTY_CJK_NOISE_TOKENS:
            continue
        if tok.isdigit():
            num_tokens.append(tok)
            continue
        if _RE_SUBSTANTIVE_OUTSIDE.search(tok):
            return True
    if len(num_tokens) == 1 and len(num_tokens[0]) == 4 and 2000 <= int(num_tokens[0]) <= 2035:
        return False  # 唯一数字为当代年份时不作片名（[熊猫].2024.S01E01 保留括号标题）
    if len(num_tokens) >= 2:
        return True
    if len(num_tokens) == 1 and (has_explicit_ep or has_bracket_year):
        return True
    return False


def is_dirty_bracket_group(inner: str, *, src: str, span_start: int, span_end: int) -> bool:
    """判定括号内容是否应作为压制组/引流标签剥离（条件组强检外部非空标题）。"""
    clean = str(inner or "").strip()
    if not clean:
        return True
    low = clean.lower()
    if low in DIRTY_CJK_NOISE_TOKENS:
        return True
    if low in UNAMBIGUOUS_BRACKET_GROUPS:
        return has_substantive_outside_title(src, span_start, span_end)
    if low in CONDITIONAL_BRACKET_GROUPS:
        return has_substantive_outside_title(src, span_start, span_end)
    # 复合压制组块如 `幻樱字幕组` / `幻想乐园字幕组` / `凤凰天使TSKS韩剧社`
    for grp in _SUBSTR_BRACKET_GROUPS:
        if len(grp) >= 3 and grp in low:
            return has_substantive_outside_title(src, span_start, span_end)
    return False


__all__ = [
    "CONDITIONAL_BRACKET_GROUPS",
    "DIRTY_CJK_NOISE_TOKENS",
    "DIRTY_QUALITY_MARKETING_TOKENS",
    "DIRTY_SPAM_NOISE_TOKENS",
    "EXTRA_ANIME_SUBGROUP_HINTS",
    "PT_RELEASE_GROUPS",
    "RE_INNER_BRACKET",
    "RE_PACK_COUNT",
    "RE_POST_SE_YEAR",
    "RE_QUALITY_CHAIN",
    "RE_SOCIAL_PREFIX",
    "UNAMBIGUOUS_BRACKET_GROUPS",
    "has_substantive_outside_title",
    "is_dirty_bracket_group",
    "is_promo_tag",
    "is_release_tag",
    "strip_bracket_promos",
    "strip_community_filename_tags",
]
