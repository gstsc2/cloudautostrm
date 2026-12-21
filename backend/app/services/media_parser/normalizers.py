"""纯无状态文本规范化：HTML 反转义、繁简转换、纯 Python 中文数字(0..9999)、拆字还原与前缀/合集剥离。"""

from __future__ import annotations

import html
import re

from app.services.media_parser.types import (
    STOP_ROOT_DIRS,
    TRANSPARENT_WRAPPER_DIRS,
    is_transparent_wrapper_dir,
)

# 高频港台/动漫繁体 → 简体一对一映射表（零外部 C 依赖）
_TRAD_TO_SIMP_PAIRS: tuple[tuple[str, str], ...] = (
    ("員", "员"), ("靂", "雳"), ("樞", "枢"), ("譚", "谭"), ("爾", "尔"),
    ("窯", "窑"), ("駛", "驶"), ("嶼", "屿"), ("橫", "横"),
    ("戶", "户"), ("爲", "为"), ("衆", "众"), ("綫", "线"), ("峯", "峰"), ("羣", "群"), ("祕", "秘"),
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
    ("疊", "叠"), ("擺", "摆"), ("掛", "挂"), ("貼", "贴"), ("鑄", "铸"), ("鍛", "锻"),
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
    ("虧", "亏"), ("慶", "庆"), ("餘", "余"), ("個", "个"), ("夥", "伙"), ("黨", "党"), ("係", "系"),
    ("質", "质"), ("譯", "译"), ("壓", "压"), ("佈", "布"), ("賞", "赏"), ("爛", "烂"),
    ("綜", "综"), ("藝", "艺"), ("陸", "陆"), ("臺", "台"), ("歐", "欧"), ("烏", "乌"),
    ("蘭", "兰"), ("紐", "纽"), ("倫", "伦"), ("羅", "罗"), ("麥", "麦"), ("韓", "韩"),
    ("鮮", "鲜"), ("緬", "缅"), ("臘", "腊"), ("眾", "众"), ("蓮", "莲"), ("諜", "谍"),
    ("鍊", "链"), ("鏈", "链"), ("鋸", "锯"), ("職", "职"), ("迴", "回"), ("櫻", "樱"),
    ("鳴", "鸣"), ("澤", "泽"), ("遙", "遥"), ("蒼", "苍"), ("瓊", "琼"), ("瑤", "瑶"),
    ("鳳", "凤"), ("嵐", "岚"), ("淵", "渊"), ("凜", "凛"), ("熾", "炽"), ("燼", "烬"),
    ("訣", "诀"), ("誅", "诛"),
    ("魘", "魇"), ("魅", "魅"), ("軀", "躯"), ("骸", "骸"), ("詭", "诡"), ("謎", "谜"),
    ("諜", "谍"), ("劍", "剑"), ("鋒", "锋"), ("鎧", "铠"), ("煉", "炼"), ("獄", "狱"),
    ("審", "审"), ("懲", "惩"), ("懺", "忏"), ("憐", "怜"), ("戀", "恋"), ("懼", "惧"),
    ("憤", "愤"), ("懷", "怀"), ("懸", "悬"), ("戲", "戏"), ("攔", "拦"), ("擁", "拥"),
    ("擇", "择"), ("擊", "击"), ("擋", "挡"), ("據", "据"), ("擠", "挤"), ("擬", "拟"),
    ("擴", "扩"), ("攝", "摄"), ("攤", "摊"), ("攬", "揽"), ("敵", "敌"), ("斂", "敛"),
    ("數", "数"), ("斬", "斩"), ("無", "无"), ("時", "时"), ("曉", "晓"), ("暫", "暂"),
    ("暢", "畅"), ("曆", "历"), ("會", "会"), ("殺", "杀"), ("權", "权"), ("傑", "杰"),
    ("極", "极"), ("構", "构"), ("槍", "枪"), ("標", "标"), ("樂", "乐"), ("樓", "楼"),
    ("機", "机"), ("歡", "欢"), ("歲", "岁"), ("歷", "历"), ("歸", "归"), ("殘", "残"),
    ("殼", "壳"), ("毀", "毁"), ("氣", "气"), ("決", "决"), ("沖", "冲"), ("沒", "没"),
    ("測", "测"), ("湧", "涌"), ("湯", "汤"), ("滅", "灭"), ("溫", "温"), ("滾", "滚"),
    ("滿", "满"), ("漢", "汉"), ("漲", "涨"), ("漸", "渐"), ("潔", "洁"), ("潛", "潜"),
    ("潮", "潮"), ("濁", "浊"), ("濃", "浓"), ("濕", "湿"), ("濟", "济"), ("濤", "涛"),
    ("濫", "滥"), ("濱", "滨"), ("灣", "湾"), ("災", "灾"), ("為", "为"), ("無", "无"),
    ("煙", "烟"), ("熱", "热"), ("燈", "灯"), ("燒", "烧"), ("營", "营"), ("燦", "灿"),
    ("爛", "烂"), ("爭", "争"), ("為", "为"), ("爵", "爵"), ("牆", "墙"), ("犧", "牺"),
    ("獨", "独"), ("獲", "获"), ("獵", "猎"), ("獸", "兽"), ("獻", "献"), ("現", "现"),
    ("環", "环"), ("瓊", "琼"), ("產", "产"), ("畝", "亩"), ("異", "异"), ("當", "当"),
    ("疊", "叠"), ("瘋", "疯"), ("療", "疗"), ("癡", "痴"), ("發", "发"), ("盡", "尽"),
    ("監", "监"), ("盤", "盘"), ("盧", "卢"), ("眾", "众"), ("睜", "睁"), ("瞞", "瞒"),
    ("矚", "瞩"), ("礦", "矿"), ("碼", "码"), ("磚", "砖"), ("確", "确"), ("礙", "碍"),
    ("禱", "祷"), ("禍", "祸"), ("禦", "御"), ("禪", "禅"), ("禮", "礼"), ("離", "离"),
    ("種", "种"), ("稱", "称"), ("穩", "稳"), ("窮", "穷"), ("窺", "窥"), ("竄", "窜"),
    ("竅", "窍"), ("競", "竞"), ("筆", "笔"), ("築", "筑"), ("簡", "简"), ("籌", "筹"),
    ("簽", "签"), ("籠", "笼"), ("類", "类"), ("紀", "纪"), ("約", "约"), ("紅", "红"),
    ("納", "纳"), ("純", "纯"), ("紙", "纸"), ("級", "级"), ("紛", "纷"), ("素", "素"),
    ("細", "细"), ("終", "终"), ("組", "组"), ("結", "结"), ("絕", "绝"), ("給", "给"),
    ("統", "统"), ("絲", "丝"), ("經", "经"), ("綜", "综"), ("綠", "绿"), ("維", "维"),
    ("網", "网"), ("綴", "缀"), ("線", "线"), ("練", "练"), ("編", "编"), ("緩", "缓"),
    ("緬", "缅"), ("締", "缔"), ("緣", "缘"), ("縛", "缚"), ("縫", "缝"), ("縮", "缩"),
    ("縱", "纵"), ("總", "总"), ("績", "绩"), ("繁", "繁"), ("織", "织"), ("繞", "绕"),
    ("繪", "绘"), ("繼", "继"), ("續", "续"), ("纏", "缠"), ("罰", "罚"), ("罷", "罢"),
    ("羅", "罗"), ("羈", "羁"), ("義", "义"), ("習", "习"), ("翻", "翻"), ("聖", "圣"),
    ("聞", "闻"), ("聯", "联"), ("聰", "聪"), ("聲", "声"), ("職", "职"), ("聽", "听"),
    ("肅", "肃"), ("脅", "胁"), ("脈", "脉"), ("脫", "脱"), ("脹", "胀"), ("腦", "脑"),
    ("腳", "脚"), ("腸", "肠"), ("膚", "肤"), ("膠", "胶"), ("膩", "腻"), ("膽", "胆"),
    ("臉", "脸"), ("臟", "脏"), ("臨", "临"), ("臺", "台"), ("與", "与"), ("興", "兴"),
    ("舉", "举"), ("舊", "旧"), ("艙", "舱"), ("艦", "舰"), ("艱", "艰"), ("豔", "艳"),
    ("藝", "艺"), ("節", "节"), ("範", "范"), ("草", "草"), ("荒", "荒"), ("榮", "荣"),
    ("藥", "药"), ("萊", "莱"), ("華", "华"), ("萬", "万"), ("葉", "叶"), ("著", "著"),
    ("蓋", "盖"), ("蒼", "苍"), ("蘇", "苏"), ("蘋", "苹"), ("蘭", "兰"), ("處", "处"),
    ("虛", "虚"), ("號", "号"), ("虧", "亏"), ("蟲", "虫"), ("衝", "冲"), ("衛", "卫"),
    ("補", "补"), ("裝", "装"), ("製", "制"), ("複", "复"), ("襲", "袭"), ("見", "见"),
    ("規", "规"), ("視", "视"), ("親", "亲"), ("覺", "觉"), ("覽", "览"), ("觀", "观"),
    ("觸", "触"), ("計", "计"), ("訊", "讯"), ("討", "讨"), ("訓", "训"), ("託", "托"),
    ("記", "记"), ("訛", "讹"), ("訴", "诉"), ("診", "诊"), ("證", "证"), ("評", "评"),
    ("詛", "诅"), ("詞", "词"), ("詢", "询"), ("試", "试"), ("詩", "诗"), ("話", "话"),
    ("詭", "诡"), ("該", "该"), ("詳", "详"), ("誇", "夸"), ("認", "认"), ("誕", "诞"),
    ("誘", "诱"), ("語", "语"), ("誠", "诚"), ("誤", "误"), ("說", "说"), ("誰", "谁"),
    ("課", "课"), ("調", "调"), ("談", "谈"), ("請", "请"), ("論", "论"), ("諦", "谛"),
    ("謎", "谜"), ("謙", "谦"), ("講", "讲"), ("謝", "谢"), ("謠", "谣"), ("謹", "谨"),
    ("譜", "谱"), ("警", "警"), ("譯", "译"), ("議", "议"), ("護", "护"), ("譽", "誉"),
    ("讀", "读"), ("變", "变"), ("讓", "让"), ("讚", "赞"), ("豈", "岂"), ("豐", "丰"),
    ("負", "负"), ("財", "财"), ("貢", "贡"), ("貧", "贫"), ("貨", "货"), ("販", "贩"),
    ("責", "责"), ("貫", "贯"), ("貳", "贰"), ("貴", "贵"), ("貶", "贬"), ("買", "买"),
    ("貸", "贷"), ("費", "费"), ("貼", "贴"), ("貿", "贸"), ("賀", "贺"), ("資", "资"),
    ("賈", "贾"), ("賊", "贼"), ("賓", "宾"), ("賜", "赐"), ("賞", "赏"), ("賠", "赔"),
    ("賢", "贤"), ("賣", "卖"), ("賤", "贱"), ("賦", "赋"), ("質", "质"), ("賬", "账"),
    ("賭", "赌"), ("賴", "赖"), ("賺", "赚"), ("購", "购"), ("賽", "赛"), ("贈", "赠"),
    ("贊", "赞"), ("贏", "赢"), ("赤", "赤"), ("趙", "赵"), ("趕", "赶"), ("趨", "趋"),
    ("跡", "迹"), ("踐", "践"), ("踴", "踊"), ("踏", "踏"), ("躍", "跃"), ("車", "车"),
    ("軌", "轨"), ("軍", "军"), ("軒", "轩"), ("軟", "软"), ("軸", "轴"), ("較", "较"),
    ("載", "载"), ("輔", "辅"), ("輕", "轻"), ("輛", "辆"), ("輝", "辉"), ("輩", "辈"),
    ("輪", "轮"), ("輯", "辑"), ("輸", "输"), ("轉", "转"), ("轟", "轰"), ("辭", "辞"),
    ("辯", "辩"), ("農", "农"), ("這", "这"), ("進", "进"), ("遠", "远"), ("違", "违"),
    ("連", "连"), ("遲", "迟"), ("遷", "迁"), ("選", "选"), ("遺", "遗"), ("遼", "辽"),
    ("邁", "迈"), ("還", "还"), ("邊", "边"), ("邏", "逻"), ("鄧", "邓"), ("郵", "邮"),
    ("鄰", "邻"), ("鄭", "郑"), ("鄉", "乡"), ("醜", "丑"), ("醫", "医"), ("釀", "酿"),
    ("釋", "释"), ("里", "里"), ("針", "针"), ("釣", "钓"), ("鈍", "钝"), ("鈴", "铃"),
    ("鉛", "铅"), ("鉤", "钩"), ("銀", "银"), ("銅", "铜"), ("銘", "铭"), ("銳", "锐"),
    ("銷", "销"), ("鋒", "锋"), ("鋼", "钢"), ("錄", "录"), ("錢", "钱"), ("錦", "锦"),
    ("錫", "锡"), ("錯", "错"), ("鍋", "锅"), ("鍵", "键"), ("鍾", "钟"), ("鎮", "镇"),
    ("鏡", "镜"), ("鏈", "链"), ("鐵", "铁"), ("鑑", "鉴"), ("鑒", "鉴"), ("鑽", "钻"),
    ("長", "长"), ("門", "门"), ("閃", "闪"), ("閉", "闭"), ("開", "开"), ("閏", "闰"),
    ("閒", "闲"), ("間", "间"), ("悶", "闷"), ("閘", "闸"), ("鬧", "闹"), ("聞", "闻"),
    ("閣", "阁"), ("閥", "阀"), ("閨", "闺"), ("閩", "闽"), ("閱", "阅"), ("關", "关"),
    ("闡", "阐"), ("隊", "队"), ("陽", "阳"), ("陰", "阴"), ("陣", "阵"), ("階", "阶"),
    ("際", "际"), ("陸", "陆"), ("陳", "陈"), ("險", "险"), ("隨", "随"), ("隱", "隐"),
    ("隸", "隶"), ("隻", "只"), ("雙", "双"), ("雜", "杂"), ("雞", "鸡"), ("離", "离"),
    ("難", "难"), ("雲", "云"), ("電", "电"), ("震", "震"), ("霧", "雾"), ("露", "露"),
    ("霸", "霸"), ("靈", "灵"), ("靜", "静"), ("面", "面"), ("韓", "韩"), ("韻", "韵"),
    ("響", "响"), ("頁", "页"), ("頂", "顶"), ("項", "项"), ("順", "顺"), ("須", "须"),
    ("頑", "顽"), ("顧", "顾"), ("頓", "顿"), ("頒", "颁"), ("預", "预"), ("領", "领"),
    ("頗", "颇"), ("頻", "频"), ("題", "题"), ("額", "额"), ("顏", "颜"), ("願", "愿"),
    ("類", "类"), ("顛", "颠"), ("風", "风"), ("飄", "飘"), ("飛", "飞"), ("飢", "饥"),
    ("飯", "饭"), ("飲", "饮"), ("飾", "饰"), ("飽", "饱"), ("餅", "饼"), ("養", "养"),
    ("餐", "餐"), ("餓", "饿"), ("餘", "余"), ("館", "馆"), ("馬", "马"), ("驅", "驱"),
    ("駐", "驻"), ("駕", "驾"), ("驗", "验"), ("騎", "骑"), ("騙", "骗"), ("騷", "骚"),
    ("驚", "惊"), ("驟", "骤"), ("體", "体"), ("高", "高"), ("髮", "发"), ("鬥", "斗"),
    ("鬧", "闹"), ("鬱", "郁"), ("鬼", "鬼"), ("魂", "魂"), ("魅", "魅"), ("魔", "魔"),
    ("魚", "鱼"), ("魯", "鲁"), ("鮮", "鲜"), ("鳥", "鸟"), ("鳳", "凤"), ("鳴", "鸣"),
    ("鴉", "鸦"), ("鴨", "鸭"), ("鴻", "鸿"), ("鵝", "鹅"), ("鶴", "鹤"), ("鷹", "鹰"),
    ("麗", "丽"), ("麥", "麦"), ("麵", "面"), ("黃", "黄"), ("點", "点"), ("黨", "党"),
    ("齊", "齐"), ("齋", "斋"), ("齒", "齿"), ("齡", "龄"), ("龍", "龙"), ("龜", "龟"),
)
_TRAD_TO_SIMP_TABLE = str.maketrans({t: s for t, s in _TRAD_TO_SIMP_PAIRS})

# 纯 Python 中文数字表（支持 0..9999，绝不依赖 C 扩展 cn2an）
_CN_DIGIT_VALUES: dict[str, int] = {
    "零": 0, "〇": 0, "○": 0,
    "一": 1, "壹": 1,
    "二": 2, "两": 2, "兩": 2, "贰": 2, "貳": 2,
    "三": 3, "叁": 3, "參": 3,
    "四": 4, "肆": 4,
    "五": 5, "伍": 5,
    "六": 6, "陆": 6, "陸": 6,
    "七": 7, "柒": 7,
    "八": 8, "捌": 8,
    "九": 9, "玖": 9,
}
_CN_UNIT_VALUES: dict[str, int] = {
    "十": 10, "拾": 10,
    "百": 100, "佰": 100,
    "千": 1000, "仟": 1000,
}


_RE_ZERO_WIDTH = re.compile("[\u200b-\u200f\ufeff\u2060]+")
_RE_JOINT_GROUP_AMP = re.compile(r"(?<=字幕[组社組])[&＆+](?=[\u4e00-\u9fffA-Za-z])")


def unescape_media_name(text: str | None) -> str:
    """入口前置 HTML 反转义（兼容 Telegram / Web 源的 &amp; &#39; &quot; 等实体）。"""
    s = _RE_ZERO_WIDTH.sub("", str(text or ""))
    if not s or "&" not in s:
        return s
    return html.unescape(s)


def trad_to_simp(text: str | None) -> str:
    """港台/动漫繁体 → 简体快速映射（C 级 str.translate，微秒级）。"""
    if not text:
        return ""
    return str(text).translate(_TRAD_TO_SIMP_TABLE)


def parse_cn_number(raw: str | int | None) -> int | None:
    """纯 Python 解析阿拉伯数字或中文数字（支持 0..9999，含 零〇一二两三四五六七八九十百千）。"""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw if 0 <= raw <= 9999 else None
    s = str(raw).strip()
    if not s or len(s) > 16:
        return None
    if s.isascii() and s.isdigit():
        val = int(s)
        return val if 0 <= val <= 9999 else None

    # 纯零（如 "零" / "〇"）
    if all(ch in ("零", "〇", "○") for ch in s):
        return 0

    total = 0
    current = 0
    has_digit = False
    last_unit = 10000
    had_zero = False
    seen_unit = False

    for ch in s:
        if ch in _CN_DIGIT_VALUES:
            d = _CN_DIGIT_VALUES[ch]
            if d == 0:
                had_zero = True
                has_digit = True
                continue
            if has_digit and not seen_unit and not had_zero:
                # 连续纯数字字面写法（如 "二零二四" 不作集号，但 "一二" 仅允许 ≤4 位且无单位）
                current = current * 10 + d
            else:
                current = d
            has_digit = True
        elif ch in _CN_UNIT_VALUES:
            unit = _CN_UNIT_VALUES[ch]
            if unit >= last_unit and seen_unit:
                return None
            mult = current if current > 0 else (1 if (unit == 10 and not had_zero) else 0)
            if mult == 0 and unit == 10 and had_zero:
                mult = 1
            if mult == 0:
                return None
            total += mult * unit
            current = 0
            last_unit = unit
            had_zero = False
            seen_unit = True
            has_digit = True
        else:
            return None

    # 口语省略尾单位：如 "一百五"→150、"一千二"→1200（仅当非零且未插入"零"且前一位是百/千）
    if current > 0:
        if seen_unit and not had_zero and current < 10 and last_unit in (100, 1000):
            total += current * (last_unit // 10)
        else:
            total += current

    return total if 0 <= total <= 9999 else None


# 剥离无括号行首平台与修饰前缀（兼容点分/连字符平台名如 `HBO.Max.` / `Apple.TV+.` / `芒果.TV.`）
_RE_LEADING_PLATFORM_PREFIX = re.compile(
    r"^(?:(?:腾讯视频|芒果[\s._\-]*TV|爱奇艺|优酷视频?|优酷|央视频|哔哩哔哩|B站|bilibili|"
    r"Netflix|Disney\+|Amazon|Apple[\s._\-]*TV\+?|HBO[\s._\-]*Max|"
    r"4K\s*蓝光原盘|蓝光原盘|未删减完整版|未删减版|高清无水印|官方正版|独播剧场)"
    r"[\s._\-:：|]+)+",
    re.I,
)

# 新番前缀与港台地区/字幕尾标剥离
_RE_ANIME_SEASON_PREFIX = re.compile(
    # 每个前缀独立提交。引导符和括号内空白各只扫描一次，年份数字仍可回退给月份。
    r"^(?>[\s★☆※●◆■]*+(?:[\[【(（]\s*+)?(?:19|20)?\d{0,2}年?\s*+\d{1,2}月新番"
    r"(?:\s*+[\]】)）])?[\s★☆._\-/|]*(?=$|[\s\[【(（\u4e00-\u9fffA-Za-z0-9]))+",
    re.I,
)
_RE_ANIME_NOISE_TAGS = re.compile(
    r"(?:[\[【(（]\s*(?:仅限港澳台地区|仅限港澳台|港澳台地区|Baha|BIG5|CHS\s*[&＆/+]\s*CHT|CHT\s*[&＆/+]\s*CHS|"
    r"简繁(?:日)?(?:内封|内嵌|外挂)?字幕?|简日双语|繁日双语|内封字幕|内嵌字幕)\s*[\]】)）])",
    re.I,
)

# 多季合集尾缀（如 `一人之下.1-5季全` / `庆余年全3季` / `S01-S05`）
_RE_MULTI_SEASON_RANGE = re.compile(
    r"(?:第?\s*\d{1,2}\s*[-~～至到]\s*\d{1,2}\s*季\s*全?|"
    r"全\s*\d{1,2}\s*季|"
    r"(?<![A-Za-z0-9])S0?\d{1,2}\s*[-~～至到]\s*S?0?\d{1,2}(?![A-Za-z0-9])|"
    r"Season\s*0?\d{1,2}\s*[-~～至到]\s*(?:Season\s*)?0?\d{1,2})",
    re.I,
)
_RE_COLLECTION_DIR_SUFFIX = re.compile(
    r"(?:第?\s*\d{1,2}\s*[-~～至到]\s*\d{1,2}\s*季\s*全?|全\s*\d{1,2}\s*季|"
    r"(?<![A-Za-z0-9])S0?\d{1,2}\s*[-~～至到]\s*S?0?\d{1,2}(?![A-Za-z0-9])|"
    r"Season\s*0?\d{1,2}\s*[-~～至到]\s*(?:Season\s*)?0?\d{1,2}|"
    r"全集|合集|系列合集|系列全集|系列)$",
    re.I,
)

NO_VOTE_DIR_KEYWORDS: tuple[str, ...] = (
    "合集", "精选", "榜单", "推荐", "新剧", "最近", "临时", "缓存", "分享", "转存", "打包",
    "下载", "未分类", "待整理", "收件箱", "杂项", "mixed", "collection", "inbox", "temp", "tmp",
)

# 防和谐插符与扩展拆字还原
_ANTI_CENSOR_NOISE_CHAR_SET = frozenset("!@#$%^&*｜＊")
_RE_INTER_CJK_NOISE = re.compile(r"(?<=[\u4e00-\u9fff])[\-_/·・.,，、|~｜＊*+!@#$%^&丶丿丨]+(?=[\u4e00-\u9fff])")
_RE_ONLY_CJK_OR_NOISE = re.compile(r"^[\u4e00-\u9fff\s\-_/·・.,，、|~｜＊*+!@#$%^&丶丿丨]+$")
_RE_HAS_ANTI_CENSOR_SIGNAL = re.compile(r"(?<=[\u4e00-\u9fff])[!@#$%^&*｜＊丶丿丨]+(?=[\u4e00-\u9fff])")
# 单汉字间防和谐插符折叠（繁_花 → 繁花、黑·神·话·悟·空 → 黑神话悟空、流｜浪｜地｜球｜2 → 流浪地球2、满＊江＊红 → 满江红），
# 严防破坏多字译名（哈利·波特）、英文下划线（Spider_Man）或联合字幕组（[漫猫字幕组&爱恋字幕社]）
_RE_SINGLE_CJK_INTERLEAVED = re.compile(
    r"(?<![\u4e00-\u9fff])([\u4e00-\u9fff](?:[_·・｜＊][\u4e00-\u9fff])+"
    r"(?:[｜＊_](?=\d(?!\d))|[·・](?=\d+(?:\b|_)))?)(?![\u4e00-\u9fff])"
)
_RE_SINGLE_CJK_SEP = re.compile(r"[_\u00b7\u30fb\uff5c\uff0a]+")
_RE_EDGE_ANTI_CENSOR_NOISE = re.compile(
    r"(?:(?:^|(?<=[\s\[【(（]))[!@#$%^&*]+(?=[\u4e00-\u9fff])|(?<=[\u4e00-\u9fff])[!@#$%^&*]+(?=$|[\s\]】)）._\-]))"
)
_RE_SQ_OR_CN_BRACKET = re.compile(r"\[[^\]]*\]|【[^】]*】")
_RE_CJK_CHAR = re.compile(r"[\u4e00-\u9fff]")
_RE_BRACKET_GROUP_HINTS = (
    "字幕", "subs", "sub", "fansub", "汉化", "压制", "译制", "lolihouse", "vcb",
    "studio", "house", "组", "社", "字幕組", "raws", "rip",
)
_RE_BRACKET_EP_ONLY = re.compile(
    r"^(?:第\s*[0-9一二两三四五六七八九十百千零〇]{1,6}\s*[集话話期季]|S\d{1,2}E\d{1,4}|E[Pp]?\d{1,4})$",
    re.I,
)

# 无歧义强特征拆字（即使无 !@# 噪声也不可能作为正常词语出现）
_UNAMBIGUOUS_SPLIT_CHAR_MAP: tuple[tuple[str, str], ...] = (
    ("示刀", "初"),
    ("衤刀", "初"),
    ("耳东", "陈"),
)

# 仅在检测到防和谐混淆信号时才启用的拆字还原表（绝不误伤正常片名）
_SPLIT_CHAR_MAP: tuple[tuple[str, str], ...] = (
    ("示刀", "初"),
    ("衤刀", "初"),
    ("耳东", "陈"),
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
    ("禾火", "秋"),
    ("王见", "现"),
    ("木寸", "村"),
    ("氵每", "海"),
    ("火暴", "爆"),
    ("讠兑", "说"),
)

_WRAPPER_STRUCTURAL_DIR_RE = re.compile(
    r"^(?:season\s*[0-9]{1,2}|series\s*[0-9]{1,2}|s[0-9]{1,2}|第\s*[0-9一二两三四五六七八九十百]{1,4}\s*季"
    r"|specials?|sp|extras?|bonus|ova|oad|花絮|字幕|subs?|scans?|预告|先导|trailer|teaser|制作特辑|彩蛋|访谈|发布会|behind)$",
    re.I,
)
_WRAPPER_STRUCTURAL_SEASON_PREFIX_RE = re.compile(
    r"^\s*(?:season\s*[0-9]{1,2}|series\s*[0-9]{1,2}|s[0-9]{1,2}|第\s*[0-9一二两三四五六七八九十百]{1,4}\s*季)"
    r"(?:[\s._\-:：/|]+.*)?$",
    re.I,
)

_ROMAN_SEASON_MAP = {"II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6}
_RE_ORDINAL_SEASON = re.compile(r"(?<![A-Za-z0-9])(\d{1,2})(?:st|nd|rd|th)\s+Season(?![A-Za-z0-9])", re.I)
_RE_ENG_SEASON_WORD = re.compile(r"(?<![A-Za-z0-9])Season[\s._\-]+(\d{1,2})(?![A-Za-z0-9])", re.I)
_RE_ENG_PART_SEASON = re.compile(r"(?<![A-Za-z0-9])Part[\s._\-]+(\d{1,2})(?![A-Za-z0-9])", re.I)
_RE_TRAILING_ROMAN_SEASON = re.compile(r"(?<=\s)(II|III|IV)(?=$|[\s._\-])")
_RE_NORM_STRIP = re.compile(r"[\s\-_:：,.·'\"!?！？()（）\[\]【】/\\]+")


def normalize_title_key(text: str | None) -> str:
    """将片名归一化为用于比对/聚合/缓存的紧凑小写简体键。"""
    s = unescape_media_name(text)
    s = trad_to_simp(s)
    return _RE_NORM_STRIP.sub("", s).lower()


def strip_leading_platform_prefix(text: str | None) -> str:
    s = str(text or "").strip()
    if not s:
        return ""
    cleaned = _RE_LEADING_PLATFORM_PREFIX.sub("", s).strip()
    return cleaned or s


def strip_anime_release_prefixes(text: str | None) -> str:
    """剥离新番前缀（★10月新番 / 【7月新番】）与港台/字幕方括号噪声。"""
    s = str(text or "").strip()
    if not s:
        return ""
    s = _RE_ANIME_SEASON_PREFIX.sub("", s).strip()
    s = _RE_ANIME_NOISE_TAGS.sub(" ", s).strip()
    return re.sub(r"\s+", " ", s).strip()


def is_multi_season_range_dir(name: str | None) -> bool:
    """判断目录名是否表示多季合集范围（如 `一人之下.1-5季全` / `S01-S05` / `全4季`）。"""
    s = str(name or "").strip()
    if not s:
        return False
    return bool(_RE_MULTI_SEASON_RANGE.search(s))


def strip_collection_dir_suffix(name: str | None) -> str:
    s = str(name or "").strip()[:512]
    if not s:
        return ""
    cleaned = _RE_COLLECTION_DIR_SUFFIX.sub("", s).strip(" ._-")
    return cleaned or s


def is_no_vote_collection_dir(dir_name: str | None) -> bool:
    low = str(dir_name or "").strip().lower()
    if not low:
        return True
    return any(kw in low for kw in NO_VOTE_DIR_KEYWORDS)


def has_anti_censor_obfuscation(text: str | None) -> bool:
    raw = _RE_JOINT_GROUP_AMP.sub(" ", str(text or ""))  # [组A字幕组&组B字幕社] 联合发布组非防和谐
    if not raw:
        return False
    if _RE_HAS_ANTI_CENSOR_SIGNAL.search(raw):
        return True
    for match in _RE_INTER_CJK_NOISE.finditer(raw):
        tok = match.group(0)
        if len(tok) >= 2 or any(ch in _ANTI_CENSOR_NOISE_CHAR_SET for ch in tok):
            return True
    return False


def clean_anti_censorship_text(text: str | None, *, force_obfuscated: bool = False) -> tuple[str, bool]:
    """清洗汉字间防和谐插符（!@#$%^&*丶丿丨等）并按拆字表安全还原合体字。"""
    raw = str(text or "")
    if not raw:
        return "", False
    cleaned = raw
    unambiguous_hit = False
    for split_form, restored_char in _UNAMBIGUOUS_SPLIT_CHAR_MAP:
        if split_form in cleaned:
            cleaned = cleaned.replace(split_form, restored_char)
            unambiguous_hit = True
    obfuscation_detected = bool(force_obfuscated or has_anti_censor_obfuscation(cleaned))
    single_cjk_hit = False
    if _RE_SINGLE_CJK_INTERLEAVED.search(cleaned):
        collapsed = _RE_SINGLE_CJK_INTERLEAVED.sub(lambda m: _RE_SINGLE_CJK_SEP.sub("", m.group(1)), cleaned)
        if collapsed != cleaned:
            cleaned = collapsed
            single_cjk_hit = True
    if not obfuscation_detected:
        return cleaned, (unambiguous_hit or single_cjk_hit)
    cleaned = _RE_INTER_CJK_NOISE.sub("", cleaned)
    cleaned = _RE_EDGE_ANTI_CENSOR_NOISE.sub("", cleaned)
    for split_form, restored_char in _SPLIT_CHAR_MAP:
        if split_form in cleaned:
            cleaned = cleaned.replace(split_form, restored_char)
    return cleaned, True


def rescue_obfuscated_bracket_title(raw: str | None) -> str:
    """挽救被 `H【后!@会!#友!&其月】` / `【后!@会!#友!&其月】` 等括号外壳包裹的防和谐中文标题。"""
    src = str(raw or "").strip()
    if not src or ("[" not in src and "【" not in src):
        return src
    matches = list(_RE_SQ_OR_CN_BRACKET.finditer(src))
    if not matches:
        return src

    any_obf_bracket = False
    pieces: list[str] = []
    cursor = 0
    for idx, match in enumerate(matches):
        inner = match.group(0)[1:-1].strip()
        prefix = src[cursor : match.start()]
        if _RE_CJK_CHAR.search(inner) and has_anti_censor_obfuscation(inner):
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
        return re.sub(r"\s+", " ", "".join(pieces)).strip()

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


def extract_homophone_dir_hint(parent_dir: str | None, *, skip_names: set[str] | frozenset[str] = frozenset()) -> str:
    from app.services import pro_engine_bridge as _pro

    return _pro.call("identify", "extract_homophone_dir_hint", "", parent_dir, skip_names=skip_names)


def _is_generic_savepath(savepath: str | None) -> bool:
    segs = [s.strip() for s in str(savepath or "").replace("\\", "/").split("/") if s.strip()]
    if not segs:
        return True
    low = segs[-1].lower()
    return low in STOP_ROOT_DIRS or low in TRANSPARENT_WRAPPER_DIRS


def _is_obfuscated_wrapper_dir(wrapper_name: str) -> bool:
    name = str(wrapper_name or "").strip()
    if not name:
        return False
    if has_anti_censor_obfuscation(name):
        return True
    if re.match(r"^[A-Za-z0-9]{1,2}(?:【[^】]*[\u4e00-\u9fff][^】]*】|\[[^\]]*[\u4e00-\u9fff][^\]]*\])\s*$", name):
        prefix = re.split(r"[【\[]", name, maxsplit=1)[0]
        if not re.fullmatch(r"(?:[SsEe]\d|\d{1,2}|[Ss][Pp])", prefix):
            return True
    return False


def should_unwrap_single_wrapper_dir(wrapper_name: str, *, savepath: str) -> bool:
    name = str(wrapper_name or "").strip()
    if not name:
        return False
    if _WRAPPER_STRUCTURAL_DIR_RE.match(name) or _WRAPPER_STRUCTURAL_SEASON_PREFIX_RE.match(name):
        return False
    if not _is_generic_savepath(savepath):
        return True
    return _is_obfuscated_wrapper_dir(name)


def extract_roman_or_english_season(title_head: str | None, *, is_tv_context: bool = False) -> tuple[int | None, str]:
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


__all__ = [
    "NO_VOTE_DIR_KEYWORDS",
    "clean_anti_censorship_text",
    "extract_homophone_dir_hint",
    "extract_roman_or_english_season",
    "has_anti_censor_obfuscation",
    "is_multi_season_range_dir",
    "is_no_vote_collection_dir",
    "normalize_title_key",
    "parse_cn_number",
    "rescue_obfuscated_bracket_title",
    "should_unwrap_single_wrapper_dir",
    "strip_anime_release_prefixes",
    "strip_collection_dir_suffix",
    "strip_leading_platform_prefix",
    "trad_to_simp",
    "unescape_media_name",
]
