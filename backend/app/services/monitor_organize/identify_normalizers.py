"""v2.39.11: 识别前规范化与长尾补强纯逻辑工具集（繁简归一、平台前缀清洗、合集去尾、谐音目录重组、罗马/英文季号、跨季绝对集号折算、既有 NFO 复用）。"""

from __future__ import annotations

import logging
import os
import re
from typing import Any

logger = logging.getLogger(__name__)

# 高频港台繁体 → 简体映射表（零外部依赖，专攻影视/动漫译名比对）
_TRAD_CHARS = (
    "進擊俠義風雲龍傳戰國無愛時間夢記錄語話劇影電視動畫與為從來後裏點開關門學園長東車馬鳥魚飛機殺劍滅鬼靈魂魔神聖華麗實際邊緣終結續總編選異轉獵遊戲軍團隊網紅藍綠黃銀鐵鋼槍砲彈藥醫師偵探謎審判罪惡復仇歸還離別過錯對應當現實驚悚懸疑歡樂歷史萬億雙隻頭發變體廣場館島灣嶺峽際極限聲導監製輯預訪談會議節頻道線條裝備設計劃算數據資訊號碼鑰鎖護衛營救逃追蹤暗刺盜賊觀察統貴族親屬寶貝鑽錢財權勢運命約諾誓證見聞說聽讀寫問題論評價買賣購物貨幣帳單獨立聯盟幫徒師姊兒孫爺婚禮戀侶誼鄰鄉鎮縣區廳樓層間牆橋駅艦艇艙翼輪燈絡頁檔案夾盤碟捲冊書籍報紙雜誌圖樣權專曲唱歲紀歷瞬間恆願望榮耀輝煌巔傳奇憶遺孤寂掙扎奮鬥堅持放棄擇決進化覺醒爆發衝突危機災難毀甦晝陽霧雷霜燒熱溫暖乾濕濁純淨髒亂齊靜鬧響沈默吶淚髮齒頸肩臂腳跡鏡貌顏色樹葉實農莊稼糧飯湯茶館廚爐鍋盤壺桿桌椅櫃籠裹褲襪釦針織染縫補滌曬燙疊藏擺掛貼刻雕塑鑄鍛築壞損傷癒強壯症劑術診療護理喪葬墳墓廟觀壇鐘鼓經佛妖獸禽蟲龜鳳虎獅狼貓豬雞鴨鵝鴿鴉鷗蝶蟻蠍蟬躍翔潛馳驅趕隱匿顯沒退閉啟動斷連畢勝敗輸贏奪亞獎盃稱響著遠內側頂盡滿盈虧餘剩個夥黨係列回幕質效樂譯校壓佈廣賞析評榜熱門經典爛霸權綜藝陸臺歐亞灣澳門阪爾紐約倫敦羅馬柏林莫斯科聖彼得開雅耶撒冷麥曼坡吉隆馬來越印緬柬埔寨寮古朝鮮韓烏克蘭波德法國意班葡荷瑞挪威芬丹冰愛希臘埃阿廷墨拿澳紐"
)
_SIMP_CHARS = (
    "进击侠义风云龙传战国无爱时间梦记录语话剧影电视动画与为从来后里点开关门学园长东车马鸟鱼飞机杀剑灭鬼灵魂魔神圣华丽实际边缘终结续总编选异转猎游戏军团队网红蓝绿黄银铁钢枪炮弹药医师侦探谜审判罪恶复仇归还离别过错对应当现实惊悚悬疑欢乐历史万亿双只头发变体广场馆岛湾岭峡际极限声导监制辑预访谈会议节频道线条装备设计划算数据资讯号码钥锁护卫营救逃追踪暗刺盗贼观察统贵族亲属宝贝钻钱财权势命运约诺誓证见闻说听读写问题论评价买卖购物货币账单独立联盟帮徒师姊儿孙爷婚礼恋侣谊邻乡镇县区厅楼层间墙桥站舰艇舱翼轮灯络页档案夹盘碟卷册书籍报纸杂志图样权专曲唱岁纪历瞬间恒愿望荣耀辉煌巅传奇忆遗孤寂挣扎奋斗坚持放弃择决进化觉醒爆发冲突危机灾难毁苏昼阳雾雷霜烧热温暖干湿浊纯净脏乱齐静闹响沉默呐泪发齿颈肩臂脚迹镜貌颜色树叶实农庄稼粮饭汤茶馆厨炉锅盘壶杆桌椅柜笼裹裤袜扣针织染缝补涤晒烫叠藏摆挂贴刻雕塑铸锻筑坏损伤愈强壮症剂术诊疗护理丧葬坟墓庙观坛钟鼓经佛妖兽禽虫龟凤虎狮狼猫猪鸡鸭鹅鸽鸦鸥蝶蚁蝎蝉跃翔潜驰驱赶隐匿显没退闭启动断连毕胜败输赢夺亚奖杯称响著远内侧顶尽满盈亏余剩个伙党系列回幕质效乐译校压布广赏析评榜热门经典烂霸权综艺陆台欧亚湾澳门阪尔纽约伦敦罗马柏林莫斯科圣彼得开雅耶撒冷麦曼坡吉隆马来越印缅柬埔寨寮古朝鲜韩乌克兰波德国意班葡荷瑞挪威芬丹冰爱希腊埃阿廷墨拿澳纽"
)
# 以一对一安全构建映射表（避免长度错位）
_TRAD_TO_SIMP_PAIRS: tuple[tuple[str, str], ...] = (
    ("進", "进"), ("擊", "击"), ("俠", "侠"), ("義", "义"), ("風", "风"), ("雲", "云"),
    ("龍", "龙"), ("傳", "传"), ("戰", "战"), ("國", "国"), ("無", "无"), ("愛", "爱"),
    ("時", "时"), ("間", "间"), ("夢", "梦"), ("記", "记"), ("錄", "录"), ("語", "语"),
    ("話", "话"), ("劇", "剧"), ("電", "电"), ("視", "视"), ("動", "动"), ("畫", "画"),
    ("與", "与"), ("為", "为"), ("從", "从"), ("來", "来"), ("後", "后"), ("裏", "里"),
    ("點", "点"), ("開", "开"), ("關", "关"), ("門", "门"), ("學", "学"), ("園", "园"),
    ("長", "长"), ("東", "东"), ("車", "车"), ("馬", "马"), ("鳥", "鸟"), ("魚", "鱼"),
    ("飛", "飞"), ("機", "机"), ("殺", "杀"), ("劍", "剑"), ("滅", "灭"), ("靈", "灵"),
    ("聖", "圣"), ("華", "华"), ("麗", "丽"), ("實", "实"), ("際", "际"), ("邊", "边"),
    ("緣", "缘"), ("終", "终"), ("結", "结"), ("續", "续"), ("總", "总"), ("編", "编"),
    ("選", "选"), ("異", "异"), ("轉", "转"), ("獵", "猎"), ("遊", "游"), ("戲", "戏"),
    ("軍", "军"), ("團", "团"), ("隊", "队"), ("網", "网"), ("紅", "红"), ("藍", "蓝"),
    ("綠", "绿"), ("黃", "黄"), ("銀", "银"), ("鐵", "铁"), ("鋼", "钢"), ("槍", "枪"),
    ("砲", "炮"), ("彈", "弹"), ("藥", "药"), ("醫", "医"), ("師", "师"), ("偵", "侦"),
    ("審", "审"), ("惡", "恶"), ("復", "复"), ("歸", "归"), ("還", "还"), ("離", "离"),
    ("過", "过"), ("錯", "错"), ("對", "对"), ("應", "应"), ("當", "当"), ("現", "现"),
    ("驚", "惊"), ("懸", "悬"), ("歡", "欢"), ("樂", "乐"), ("歷", "历"), ("萬", "万"),
    ("億", "亿"), ("雙", "双"), ("隻", "只"), ("頭", "头"), ("發", "发"), ("變", "变"),
    ("體", "体"), ("廣", "广"), ("場", "场"), ("館", "馆"), ("島", "岛"), ("灣", "湾"),
    ("嶺", "岭"), ("峽", "峡"), ("極", "极"), ("聲", "声"), ("導", "导"), ("監", "监"),
    ("製", "制"), ("輯", "辑"), ("預", "预"), ("訪", "访"), ("談", "谈"), ("會", "会"),
    ("議", "议"), ("節", "节"), ("頻", "频"), ("線", "线"), ("條", "条"), ("裝", "装"),
    ("備", "备"), ("設", "设"), ("計", "计"), ("劃", "划"), ("數", "数"), ("據", "据"),
    ("資", "资"), ("訊", "讯"), ("號", "号"), ("碼", "码"), ("鑰", "钥"), ("鎖", "锁"),
    ("護", "护"), ("衛", "卫"), ("營", "营"), ("蹤", "踪"), ("賊", "贼"), ("觀", "观"),
    ("統", "统"), ("貴", "贵"), ("親", "亲"), ("屬", "属"), ("寶", "宝"), ("貝", "贝"),
    ("鑽", "钻"), ("錢", "钱"), ("財", "财"), ("權", "权"), ("勢", "势"), ("運", "运"),
    ("約", "约"), ("諾", "诺"), ("證", "证"), ("見", "见"), ("聞", "闻"), ("說", "说"),
    ("聽", "听"), ("讀", "读"), ("寫", "写"), ("問", "问"), ("題", "题"), ("論", "论"),
    ("評", "评"), ("價", "价"), ("買", "买"), ("賣", "卖"), ("購", "购"), ("貨", "货"),
    ("幣", "币"), ("帳", "账"), ("單", "单"), ("獨", "独"), ("聯", "联"), ("幫", "帮"),
    ("兒", "儿"), ("孫", "孙"), ("爺", "爷"), ("禮", "礼"), ("戀", "恋"), ("侶", "侣"),
    ("誼", "谊"), ("鄰", "邻"), ("鄉", "乡"), ("鎮", "镇"), ("縣", "县"), ("區", "区"),
    ("廳", "厅"), ("樓", "楼"), ("層", "层"), ("牆", "墙"), ("橋", "桥"), ("駅", "站"),
    ("艦", "舰"), ("艙", "舱"), ("輪", "轮"), ("燈", "灯"), ("絡", "络"), ("頁", "页"),
    ("檔", "档"), ("夾", "夹"), ("盤", "盘"), ("捲", "卷"), ("冊", "册"), ("書", "书"),
    ("報", "报"), ("紙", "纸"), ("雜", "杂"), ("誌", "志"), ("圖", "图"), ("樣", "样"),
    ("專", "专"), ("歲", "岁"), ("紀", "纪"), ("恆", "恒"), ("願", "愿"), ("榮", "荣"),
    ("輝", "辉"), ("巔", "巅"), ("憶", "忆"), ("遺", "遗"), ("掙", "挣"), ("奮", "奋"),
    ("鬥", "斗"), ("堅", "坚"), ("棄", "弃"), ("擇", "择"), ("決", "决"), ("覺", "觉"),
    ("衝", "冲"), ("災", "灾"), ("難", "难"), ("毀", "毁"), ("甦", "苏"), ("晝", "昼"),
    ("陽", "阳"), ("霧", "雾"), ("燒", "烧"), ("熱", "热"), ("溫", "温"), ("乾", "干"),
    ("濕", "湿"), ("濁", "浊"), ("純", "纯"), ("淨", "净"), ("髒", "脏"), ("亂", "乱"),
    ("齊", "齐"), ("靜", "静"), ("鬧", "闹"), ("響", "响"), ("沈", "沉"), ("淚", "泪"),
    ("髮", "发"), ("齒", "齿"), ("頸", "颈"), ("腳", "脚"), ("跡", "迹"), ("鏡", "镜"),
    ("顏", "颜"), ("樹", "树"), ("葉", "叶"), ("農", "农"), ("莊", "庄"), ("糧", "粮"),
    ("飯", "饭"), ("湯", "汤"), ("廚", "厨"), ("爐", "炉"), ("鍋", "锅"), ("壺", "壶"),
    ("櫃", "柜"), ("籠", "笼"), ("褲", "裤"), ("襪", "袜"), ("釦", "扣"), ("針", "针"),
    ("織", "织"), ("縫", "缝"), ("補", "补"), ("滌", "涤"), ("曬", "晒"), ("燙", "烫"),
    ("疊", "叠"), ("擺", "摆"), ("掛", "挂"), ("貼", "貼"), ("鑄", "铸"), ("鍛", "锻"),
    ("築", "筑"), ("壞", "坏"), ("損", "损"), ("傷", "伤"), ("癒", "愈"), ("強", "强"),
    ("壯", "壮"), ("劑", "剂"), ("術", "术"), ("診", "诊"), ("療", "疗"), ("喪", "丧"),
    ("墳", "坟"), ("廟", "庙"), ("壇", "坛"), ("鐘", "钟"), ("經", "经"), ("獸", "兽"),
    ("蟲", "虫"), ("龜", "龟"), ("鳳", "凤"), ("獅", "狮"), ("貓", "猫"), ("豬", "猪"),
    ("雞", "鸡"), ("鴨", "鸭"), ("鵝", "鹅"), ("鴿", "鸽"), ("鴉", "鸦"), ("鷗", "鸥"),
    ("蟻", "蚁"), ("蠍", "蝎"), ("蟬", "蝉"), ("躍", "跃"), ("馳", "驰"), ("驅", "驱"),
    ("趕", "赶"), ("隱", "隐"), ("顯", "显"), ("沒", "没"), ("閉", "闭"), ("啟", "启"),
    ("斷", "断"), ("連", "连"), ("畢", "毕"), ("勝", "胜"), ("敗", "败"), ("輸", "输"),
    ("贏", "赢"), ("奪", "夺"), ("亞", "亚"), ("獎", "奖"), ("盃", "杯"), ("稱", "称"),
    ("遠", "远"), ("內", "内"), ("側", "侧"), ("頂", "顶"), ("盡", "尽"), ("滿", "满"),
    ("虧", "亏"), ("餘", "余"), ("個", "个"), ("夥", "伙"), ("黨", "党"), ("係", "系"),
    ("質", "质"), ("譯", "译"), ("壓", "压"), ("佈", "布"), ("賞", "赏"), ("熱", "热"),
    ("門", "门"), ("經", "经"), ("爛", "烂"), ("綜", "综"), ("藝", "艺"), ("陸", "陆"),
    ("臺", "台"), ("歐", "欧"), ("烏", "乌"), ("蘭", "兰"), ("德", "德"), ("紐", "纽"),
    ("約", "约"), ("倫", "伦"), ("羅", "罗"), ("聖", "圣"), ("麥", "麦"), ("韓", "韩"),
    ("鮮", "鲜"), ("緬", "缅"), ("臘", "腊"), ("進", "进"), ("貼", "贴"), ("眾", "众"),
    ("俠", "侠"), ("跳", "跳"), ("宇", "宇"), ("宙", "宙"), ("劇", "剧"), ("集", "集"),
    ("番", "番"), ("組", "组"), ("社", "社"), ("國", "国"),
)
_TRAD_TO_SIMP_TABLE = str.maketrans({t: s for t, s in _TRAD_TO_SIMP_PAIRS})


def trad_to_simp(text: str) -> str:
    """将常见港台繁体影视/动漫译名归一化为简体，用于 TMDB 比对与检索增强。"""
    if not text:
        return ""
    return str(text).translate(_TRAD_TO_SIMP_TABLE)


# 无括号行首平台与画质修饰前缀（Item 8.3）
_RE_LEADING_PLATFORM_PREFIX = re.compile(
    r"^(?:(?:腾讯视频|芒果\s*TV|爱奇艺|优酷视频?|优酷|央视频|哔哩哔哩|B站|bilibili|"
    r"Netflix|Disney\+|Amazon|Apple\s*TV\+?|HBO\s*Max|"
    r"4K\s*蓝光原盘|蓝光原盘|未删减完整版|未删减版|高清无水印|官方正版|独播剧场)"
    r"[\s._\-:：|]+)+",
    re.I,
)


def strip_leading_platform_prefix(text: str) -> str:
    """剥离文件名/目录名开头的无括号平台与修饰词前缀（如 `腾讯视频.庆余年`、`Netflix.三体`）。"""
    s = str(text or "").strip()
    if not s:
        return ""
    cleaned = _RE_LEADING_PLATFORM_PREFIX.sub("", s).strip()
    return cleaned or s


# 合集目录尾缀（Item 6.2：`/庆余年合集/第二季/01.mkv` → `庆余年`）
_RE_COLLECTION_DIR_SUFFIX = re.compile(
    r"[\s._\-]*(?:第?\s*\d{1,2}\s*[-~～至到]\s*\d{1,2}\s*季|全\s*\d{1,2}\s*季|全集|合集|系列合集|系列全集|系列)$",
    re.I,
)


def strip_collection_dir_suffix(name: str) -> str:
    """剥离父目录尾部的合集/全集/1-N季/全N季后缀。"""
    s = str(name or "").strip()
    if not s:
        return ""
    cleaned = _RE_COLLECTION_DIR_SUFFIX.sub("", s).strip(" ._-")
    return cleaned or s


# 混放/合集类目录关键词：禁止触发跨片同目录多数投票继承（Item 6.2）
NO_VOTE_DIR_KEYWORDS: tuple[str, ...] = (
    "合集", "精选", "榜单", "推荐", "新剧", "最近", "临时", "缓存", "分享", "转存", "打包",
    "下载", "未分类", "待整理", "收件箱", "杂项", "mixed", "collection", "inbox", "temp", "tmp",
)


def is_no_vote_collection_dir(dir_name: str) -> bool:
    low = str(dir_name or "").strip().lower()
    if not low:
        return True
    return any(kw in low for kw in NO_VOTE_DIR_KEYWORDS)


# 防和谐「谐音字 + 干扰符号」目录清洗与碎片拼接（Item 5.2 + Item 23：如 `厚毁/油期-` → `厚毁油期`，`庆-鱼-年` → `庆鱼年`，`后!@会!#友!&其月` → `后会友期`；不含普通空格防误伤 `庆余年 第二季`）
_ANTI_CENSOR_NOISE_CHARS = "!@#$%^&*"
_ANTI_CENSOR_NOISE_CHAR_SET = frozenset(_ANTI_CENSOR_NOISE_CHARS)
_RE_INTER_CJK_NOISE = re.compile(r"(?<=[\u4e00-\u9fff])[\-_/·・.,，、|~*+!@#$%^&]+(?=[\u4e00-\u9fff])")
_RE_ONLY_CJK_OR_NOISE = re.compile(r"^[\u4e00-\u9fff\s\-_/·・.,，、|~*+!@#$%^&]+$")
_RE_HAS_ANTI_CENSOR_SIGNAL = re.compile(r"(?<=[\u4e00-\u9fff])[!@#$%^&*]+(?=[\u4e00-\u9fff])")
_RE_EDGE_ANTI_CENSOR_NOISE = re.compile(
    r"(?:(?:^|(?<=[\s\[【(（]))[!@#$%^&*]+(?=[\u4e00-\u9fff])|(?<=[\u4e00-\u9fff])[!@#$%^&*]+(?=$|[\s\]】)）._\-]))"
)
_RE_SQ_OR_CN_BRACKET = re.compile(r"\[[^\]]*\]|【[^】]*】")
_RE_CJK_CHAR = re.compile(r"[\u4e00-\u9fff]")
_RE_BRACKET_GROUP_HINTS = (
    "字幕", "subs", "sub", "fansub", "汉化", "压制", "译制", "lolihouse", "vcb",
    "studio", "house", "组", "社", "字幕組", "raws", "rip",
)
_RE_BRACKET_EP_ONLY = re.compile(r"^(?:第\s*[0-9一二三四五六七八九十百零〇]{1,4}\s*[集话話期季]|S\d{1,2}E\d{1,4}|E[Pp]?\d{1,4})$", re.I)

# 安全高频拆字还原表：仅在检测到防和谐混淆信号（汉字间 `!@#$%^&*` / 重复插符 / 混淆外壳）时启用，绝不误伤正常片名
_SPLIT_CHAR_MAP: tuple[tuple[str, str], ...] = (
    ("其月", "期"),
    ("木子", "李"),
    ("弓长", "张"),
    ("立早", "章"),
    ("言午", "许"),
    ("古月", "胡"),
    ("口天", "吴"),
    ("双木", "林"),
    ("日生", "星"),
    ("女马", "妈"),
    ("女子", "好"),
    ("鱼羊", "鲜"),
    ("日月", "明"),
    ("田力", "男"),
)


def _has_anti_censor_obfuscation(text: str) -> bool:
    if not text:
        return False
    if _RE_HAS_ANTI_CENSOR_SIGNAL.search(text):
        return True
    for match in _RE_INTER_CJK_NOISE.finditer(text):
        tok = match.group(0)
        if len(tok) >= 2 or any(ch in _ANTI_CENSOR_NOISE_CHAR_SET for ch in tok):
            return True
    return False


def clean_anti_censorship_text(text: str, *, force_obfuscated: bool = False) -> tuple[str, bool]:
    """清洗汉字间防和谐插符（!@#$%^& 等）并在命中防和谐信号时按安全拆字表还原合体字。

    返回 `(cleaned_text, obfuscation_detected)`。
    """
    raw = str(text or "")
    if not raw:
        return "", False
    obfuscation_detected = bool(force_obfuscated or _has_anti_censor_obfuscation(raw))
    if not obfuscation_detected:
        return raw, False
    cleaned = _RE_INTER_CJK_NOISE.sub("", raw)
    cleaned = _RE_EDGE_ANTI_CENSOR_NOISE.sub("", cleaned)
    for split_form, restored_char in _SPLIT_CHAR_MAP:
        if split_form in cleaned:
            cleaned = cleaned.replace(split_form, restored_char)
    return cleaned, True


def rescue_obfuscated_bracket_title(raw: str) -> str:
    """挽救被 `H【后!@会!#友!&其月】` / `【后!@会!#友!&其月】` 等括号外壳包裹的防和谐中文标题。

    - 若括号内含汉字间 `!@#$%^&*` / 多重防和谐信号，原地将括号替换为清洗还原后的片名，并剥离括号前紧贴的 1–2 位无意义字母数字前缀（如 `H`）；
    - 若全串仅含单个含汉字标题括号且括号外为空或仅有 1–2 位 ASCII 前缀（非 `S1`/`E1`/`SP`），直接提取并还原括号内中文主干。
    """
    src = str(raw or "").strip()
    if not src or ("[" not in src and "【" not in src):
        return src

    matches = list(_RE_SQ_OR_CN_BRACKET.finditer(src))
    if not matches:
        return src

    # Pass 1: 括号内明确含防和谐混淆信号 → 原地解壳清洗（兼容 `H【后!@会!#友!&其月】.20261204.4K` 等带后续日期/画质的文件名）
    any_obf_bracket = False
    pieces: list[str] = []
    cursor = 0
    for idx, match in enumerate(matches):
        inner = match.group(0)[1:-1].strip()
        prefix = src[cursor : match.start()]
        if _RE_CJK_CHAR.search(inner) and _has_anti_censor_obfuscation(inner):
            any_obf_bracket = True
            cleaned_inner, _ = clean_anti_censorship_text(inner, force_obfuscated=True)
            if idx == 0:
                stripped_prefix = prefix.strip(" ._-")
                if (
                    stripped_prefix
                    and len(stripped_prefix) <= 2
                    and stripped_prefix.isascii()
                    and stripped_prefix.isalnum()
                    and not re.fullmatch(r"(?:[SsEe]\d|\d{1,2}|[Ss][Pp])", stripped_prefix)
                ):
                    prefix = ""
            pieces.append(prefix)
            pieces.append(f" {cleaned_inner} ")
        else:
            pieces.append(prefix)
            pieces.append(match.group(0))
        cursor = match.end()
    if any_obf_bracket:
        pieces.append(src[cursor:])
        rescued = re.sub(r"\s+", " ", "".join(pieces)).strip()
        return rescued

    # Pass 2: 单个 CJK 括号外壳且括号外为空或 1-2 位 ASCII 前缀（如 `H【后会友其月】` / `【后会友期】`）
    if len(matches) == 1:
        inner = matches[0].group(0)[1:-1].strip()
        lower = inner.lower()
        if (
            inner
            and _RE_CJK_CHAR.search(inner)
            and not any(kw in lower for kw in _RE_BRACKET_GROUP_HINTS)
            and not _RE_BRACKET_EP_ONLY.match(inner)
        ):
            outside = _RE_SQ_OR_CN_BRACKET.sub(" ", src).strip()
            outside_compact = re.sub(r"[\s._\-]+", "", outside)
            is_short_ascii_prefix = bool(
                outside_compact
                and len(outside_compact) <= 2
                and outside_compact.isascii()
                and outside_compact.isalnum()
                and not re.fullmatch(r"(?:[SsEe]\d|\d{1,2}|[Ss][Pp])", outside_compact)
            )
            if outside_compact == "" or is_short_ascii_prefix:
                cleaned_inner, _ = clean_anti_censorship_text(inner, force_obfuscated=is_short_ascii_prefix)
                return cleaned_inner.strip() or src

    return src


def extract_homophone_dir_hint(parent_dir: str, *, skip_names: set[str] | frozenset[str] = frozenset()) -> str:
    """把防和谐谐音/符号干扰的目录路径洗成紧凑中文候选（如 `厚毁/油期-` → `厚毁油期`，`庆-鱼-年` → `庆鱼年`，`H【后!@会!#友!&其月】` → `后会友期`）。"""
    segs = [s.strip() for s in str(parent_dir or "").replace("\\", "/").split("/") if s.strip()]
    if not segs:
        return ""
    skip_low = {s.lower() for s in skip_names}
    # 检查最后 2–3 层是否为 1–3 字中文碎片嵌套目录（如 `厚毁/油期-`，且排除 综艺/电影/电视剧 等库目录）
    tail_cjk_frags: list[str] = []
    frag_has_obf = False
    for seg in reversed(segs[-3:]):
        if _has_anti_censor_obfuscation(seg):
            frag_has_obf = True
        cleaned = re.sub(r"[\s\-_/·・.,，、|~*+!@#$%^&]+", "", seg)
        if (
            cleaned
            and cleaned.lower() not in skip_low
            and seg.lower() not in skip_low
            and _RE_ONLY_CJK_OR_NOISE.match(seg)
            and 1 <= len(cleaned) <= 3
        ):
            tail_cjk_frags.append(cleaned)
        else:
            break
    if len(tail_cjk_frags) >= 2:
        joined = "".join(reversed(tail_cjk_frags))
        if frag_has_obf:
            joined, _ = clean_anti_censorship_text(joined, force_obfuscated=True)
        if 2 <= len(joined) <= 12:
            return joined
    # 单层目录含括号混淆外壳或汉字间穿插干扰符号（如 `H【后!@会!#友!&其月】` / `厚·毁·油·期` / `庆-鱼-年`）
    leaf = segs[-1]
    if leaf.lower() not in skip_low:
        rescued_leaf = rescue_obfuscated_bracket_title(leaf)
        if rescued_leaf != leaf and _RE_CJK_CHAR.search(rescued_leaf):
            cleaned_rescued, _ = clean_anti_censorship_text(rescued_leaf)
            compacted = re.sub(r"^[\s\-_·・.,|~*+!@#$%^&]+|[\s\-_·・.,|~*+!@#$%^&]+$", "", cleaned_rescued)
            if len(compacted) >= 2:
                return compacted
        if _RE_INTER_CJK_NOISE.search(leaf):
            cleaned_leaf, detected = clean_anti_censorship_text(leaf)
            compacted = _RE_INTER_CJK_NOISE.sub("", cleaned_leaf) if not detected else cleaned_leaf
            compacted = re.sub(r"^[\s\-_·・.,|~*+!@#$%^&]+|[\s\-_·・.,|~*+!@#$%^&]+$", "", compacted)
            if compacted != leaf and len(compacted) >= 2:
                return compacted
    return ""


# 追剧单壳子目录脱壳共享判定（供 drama_executor 与 task_share_preview 共用）
_WRAPPER_STRUCTURAL_DIR_RE = re.compile(
    r"^(?:season\s*[0-9]{1,2}|series\s*[0-9]{1,2}|s[0-9]{1,2}|第\s*[0-9一二三四五六七八九十]{1,3}\s*季"
    r"|specials?|sp|extras?|bonus|ova|oad|花絮|字幕|subs?|scans?|预告|先导|trailer|teaser|制作特辑|彩蛋|访谈|发布会|behind)$",
    re.I,
)
_WRAPPER_STRUCTURAL_SEASON_PREFIX_RE = re.compile(
    r"^\s*(?:season\s*[0-9]{1,2}|series\s*[0-9]{1,2}|s[0-9]{1,2}|第\s*[0-9一二三四五六七八九十]{1,3}\s*季)"
    r"(?:[\s._\-:：/|]+.*)?$",
    re.I,
)
_GENERIC_SAVEPATH_NAMES: frozenset[str] = frozenset(
    {
        "电影", "电视剧", "剧集", "动漫", "动画", "纪录片", "综艺", "媒体库", "媒体", "影视", "影音", "影片", "视频",
        "动画电影", "国语电影", "外语电影", "华语电影", "未分类", "其他", "其它", "待整理", "未整理", "待分类", "整理",
        "待入库", "收件箱", "下载", "下载目录", "临时", "临时目录", "新文件", "新建文件夹", "新建", "转存", "转存目录",
        "保存", "分享", "默认", "默认目录", "网盘", "云盘", "本地", "资源", "合集", "根目录",
        "国漫", "日番", "韩剧", "日韩剧", "日剧", "欧美剧", "国产剧", "儿童", "动画剧集", "追剧", "连载", "剧场", "番剧", "新番",
        "media", "movies", "movie", "tv", "tv shows", "shows", "series", "season", "seasons", "pack", "packs",
        "complete", "completed", "anime", "library", "video", "videos", "drama", "dramas", "variety",
        "in", "out", "input", "output", "inbox", "incoming", "download", "downloads", "tmp", "temp", "staging",
        "misc", "other", "others", "unsorted", "new", "pending", "share", "shares", "save", "saved", "files", "root",
    }
)


def _is_generic_savepath(savepath: str) -> bool:
    segs = [s.strip() for s in str(savepath or "").replace("\\", "/").split("/") if s.strip()]
    if not segs:
        return True
    return segs[-1].lower() in _GENERIC_SAVEPATH_NAMES


def _is_obfuscated_wrapper_dir(wrapper_name: str) -> bool:
    name = str(wrapper_name or "").strip()
    if not name:
        return False
    if _has_anti_censor_obfuscation(name):
        return True
    # 如 `H【后会友期】` / `A1【某剧】` 这类「1–2 位 ASCII 前缀 + 括号中文」外壳
    if re.match(r"^[A-Za-z0-9]{1,2}(?:【[^】]*[\u4e00-\u9fff][^】]*】|\[[^\]]*[\u4e00-\u9fff][^\]]*\])\s*$", name):
        prefix = re.split(r"[【\[]", name, maxsplit=1)[0]
        if not re.fullmatch(r"(?:[SsEe]\d|\d{1,2}|[Ss][Pp])", prefix):
            return True
    return False


def should_unwrap_single_wrapper_dir(wrapper_name: str, *, savepath: str) -> bool:
    """判断追剧分享根目录仅含 1 个子目录（且根无媒体文件）时是否应自动脱壳直存到 savepath。

    - 若子目录本身是标准季/结构目录（`Season 01`、`S01`、`第1季`、`Specials` 等），返回 False 保留目录层级；
    - 否则当 `savepath` 已指向具体作品目录（非 `/转存目录` / `/综艺` 等通用根）或子目录命中防和谐混淆特征时返回 True。
    """
    name = str(wrapper_name or "").strip()
    if not name:
        return False
    if _WRAPPER_STRUCTURAL_DIR_RE.match(name) or _WRAPPER_STRUCTURAL_SEASON_PREFIX_RE.match(name):
        return False
    if not _is_generic_savepath(savepath):
        return True
    return _is_obfuscated_wrapper_dir(name)


# 罗马数字与英文季号提取（Item 3.2：II / III / IV、2nd Season、Season 2、Part 2）
_ROMAN_SEASON_MAP = {"II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6}
_RE_ORDINAL_SEASON = re.compile(r"(?<![A-Za-z0-9])(\d{1,2})(?:st|nd|rd|th)\s+Season(?![A-Za-z0-9])", re.I)
_RE_ENG_SEASON_WORD = re.compile(r"(?<![A-Za-z0-9])Season[\s._\-]+(\d{1,2})(?![A-Za-z0-9])", re.I)
_RE_ENG_PART_SEASON = re.compile(r"(?<![A-Za-z0-9])Part[\s._\-]+(\d{1,2})(?![A-Za-z0-9])", re.I)
_RE_TRAILING_ROMAN_SEASON = re.compile(r"(?<=\s)(II|III|IV)(?=$|[\s._\-])")


def extract_roman_or_english_season(title_head: str, *, is_tv_context: bool = False) -> tuple[int | None, str]:
    """从标题段提取英文序数季号（`2nd Season` / `Season 2`）或动漫罗马数字季号（`Shingeki no Kyojin II`）。"""
    text = str(title_head or "").strip()
    if not text:
        return None, ""
    m = _RE_ORDINAL_SEASON.search(text)
    if m:
        s_num = int(m.group(1))
        cleaned = (text[: m.start()] + " " + text[m.end() :]).strip()
        return s_num, re.sub(r"\s+", " ", cleaned)
    m = _RE_ENG_SEASON_WORD.search(text)
    if m:
        s_num = int(m.group(1))
        cleaned = (text[: m.start()] + " " + text[m.end() :]).strip()
        return s_num, re.sub(r"\s+", " ", cleaned)
    if is_tv_context:
        m_rom = _RE_TRAILING_ROMAN_SEASON.search(text)
        if m_rom:
            # 保护 World War II 等历史专名
            before = text[: m_rom.start()].strip().lower()
            if not before.endswith("world war"):
                s_num = _ROMAN_SEASON_MAP.get(m_rom.group(1))
                if s_num:
                    cleaned = (text[: m_rom.start()] + " " + text[m_rom.end() :]).strip()
                    return s_num, re.sub(r"\s+", " ", cleaned)
        m_part = _RE_ENG_PART_SEASON.search(text)
        if m_part:
            s_num = int(m_part.group(1))
            if 2 <= s_num <= 20:
                cleaned = (text[: m_part.start()] + " " + text[m_part.end() :]).strip()
                return s_num, re.sub(r"\s+", " ", cleaned)
    return None, text


def convert_absolute_episode_via_seasons(
    seasons_full: list[dict[str, Any]] | None,
    absolute_ep: int,
    *,
    current_season: int | None = None,
) -> tuple[int, int] | None:
    """Item 3.1 + Item 8.2: 通用跨季绝对集号自动折算（不限 >999 集）。

    当识别出的集号（如 E55 / E128 / E1102）大于当季 TMDB 总集数时，
    利用 TMDB `seasons_full` 各正片季（season_number >= 1）累计集数折算为真实 `(season, episode)`。
    """
    if not isinstance(seasons_full, list) or not seasons_full or not isinstance(absolute_ep, int) or absolute_ep <= 0:
        return None
    pos_seasons: list[tuple[int, int]] = []
    for s in seasons_full:
        if not isinstance(s, dict):
            continue
        snum = s.get("season_number")
        if not isinstance(snum, int) or snum < 1:
            continue
        eps = s.get("episodes")
        ep_count = len(eps) if isinstance(eps, list) and eps else int(s.get("episode_count") or 0)
        if ep_count > 0:
            pos_seasons.append((snum, ep_count))
    if not pos_seasons:
        return None
    pos_seasons.sort(key=lambda pair: pair[0])

    # 若当季明确存在且集号落在当季范围内，则不需要折算
    cur_s = int(current_season) if isinstance(current_season, int) and current_season >= 1 else pos_seasons[0][0]
    cur_count = next((cnt for sn, cnt in pos_seasons if sn == cur_s), 0)
    if cur_count > 0 and absolute_ep <= cur_count:
        return None

    remaining = absolute_ep
    for snum, cnt in pos_seasons:
        if remaining <= cnt:
            return snum, remaining
        remaining -= cnt
    return None


_RE_NFO_TMDBID = re.compile(
    r"<\s*(?:tmdbid|uniqueid[^>]*type=[\"']tmdb[\"'][^>]*)>\s*(\d{1,10})\s*<\s*/\s*(?:tmdbid|uniqueid)\s*>",
    re.I,
)


def read_tmdbid_from_local_nfo(dir_path: str, stem: str = "") -> int | None:
    """Item 6.4: 同目录已有 `.nfo`（tvshow.nfo / 同名.nfo）零成本提取 `<tmdbid>`。"""
    if not dir_path or not os.path.isdir(dir_path):
        return None
    candidates: list[str] = []
    if stem:
        candidates.append(os.path.join(dir_path, f"{stem}.nfo"))
    candidates.append(os.path.join(dir_path, "tvshow.nfo"))
    candidates.append(os.path.join(dir_path, "movie.nfo"))
    for path in candidates:
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fp:
                content = fp.read(16384)
        except OSError as exc:
            logger.debug("read local nfo %s failed: %s", path, exc)
            continue
        m = _RE_NFO_TMDBID.search(content)
        if m and m.group(1).isdigit():
            tid = int(m.group(1))
            if tid > 0:
                return tid
    return None
