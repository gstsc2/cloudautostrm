# cloudautostrm 详细功能百科（Wiki）

> 🌐 **官方交互式主页与可视化文档站**：[https://www.hfchfc.top/](https://www.hfchfc.top/)（备用入口：[https://hfchfc.top/](https://hfchfc.top/)）  
> 💬 **官方 Telegram 交流群**：[https://t.me/cloudautostrm](https://t.me/cloudautostrm)  
> 📌 **适用版本**：`v2.37.14`（100% 纯 Python FastAPI + Vue3 + Nginx 双进程架构，SQLite / MySQL 8.0 双数据库，Alembic Head `20260911_ai_agent`）  
> 📜 **上游开源归属**：基于 `OzoO0/cloud-auto-save-x`（AGPL-3.0）归档前最后公开提交 `8e3ce1c`（2026-08-02）衍生重构，详见根目录 [`ORIGIN.md`](../ORIGIN.md) 与 [`LICENSE`](../LICENSE)。

---

## 目录索引（共 12 章，完整对齐并扩展自站内用户手册）

- [01. 正则重命名总览、三种模式与零基础符号表](#wiki-regex)（✨ 正则与魔法重命名）
- [02. 内置魔法规则（$） · 11 个魔法变量 · 五大实战示例](#wiki-magic)（✨ 正则与魔法重命名）
- [03. TMDB 智能重命名 · 23 项模板变量与 Guessit 兜底机制](#wiki-tmdb)（✨ 正则与魔法重命名）
- [04. 追剧订阅、6 大搜源短路、v2.37.7 完结口径与完结自删](#wiki-drama)（🧲 自动追剧与搜源）
- [05. 云盘 / 本地监控整理 · 三阶识别 · 四布局 · 洗版与后处理链](#wiki-organize)（🗂️ 监控整理与后处理）
- [06. 纯 Python /dl2/ 8 盘播放引擎、原生 CAS 秒传与 .cas 容灾](#wiki-dl2)（⚡ 302 播放与 CAS 秒传）
- [07. 网盘三路径区别 · 全流程扫码短信 · 软删隔离与 115 回收站](#wiki-drives)（☁️ 网盘账号与 115 离线）
- [08. 115 磁力/直链离线（v2.37.8） · 广告清洗 · Telegram 双模监控](#wiki-offline-tg)（🤖 AI、TG 与扩展插件）
- [09. 内置 AI 智能体（24 工具） · 工作流 · 自定义 Python 插件开发与 5 层护栏](#wiki-agent-plugin)（🤖 AI、TG 与扩展插件）
- [10. 三类本地缓存 · TMDB 定时刷新 · 18 种通知渠道与 OpenList 对接](#wiki-cache-notify)（⚙️ 缓存、通知与搜索配置）
- [11. 5 段式 Crontab 定时表达式语法、常见例表与 24h 调度日历](#wiki-cron)（⚙️ 缓存、通知与搜索配置）
- [12. 12 表加密 · D-12 媒体库健康方案 B · 双库迁移与 11 项系统自检](#wiki-ops-security)（🛡️ 安全、双库与运维排障）

---

<a id="wiki-regex"></a>
## 01. 正则重命名总览、三种模式与零基础符号表

> 所属分组：**✨ 正则与魔法重命名**

追剧任务里有「匹配正则（pattern）」与「替换字符串（replace）」两项：pattern 决定“转存哪些文件”（不匹配直接跳过），replace 决定“转存后叫什么”。正则采用 Python re 模块语法，反向引用必须写 \1（不是 $1）。

- 三种使用模式对照：① 全留空 → 全部按原名转存（若关联了 TMDB 且开启 Guessit 兜底，会自动按模板智能改名）；② 仅填 pattern → 仅筛选匹配到的文件、保留原名；③ 两项都填 → 筛选并按 replace 改名。
- 内置规则快捷方式：在 pattern 直接填官方 $ 魔法词（如 $TV_REGEX）并保持 replace 留空，等价于「筛选 + 重命名」全自动模式。
- 反向引用规则：pattern 中每对圆括号 ( ) 捕获到的内容按从左到右顺序依次用 \1、\2 取出；replace 末尾务必记得带 .{EXT} 或扩展名捕获组（例如 .\2），否则新文件名会丢失后缀。
- 重命名冲突保护：当多个文件改名后的目标名完全一致时，系统自动只保留体积最大的那份，其余自动跳过；勾选「忽略扩展名」后判断已存在文件时不比对扩展名，防止同集 mp4 与 mkv 重复转存。

### 三种正则使用模式一览

| pattern | replace | 实际行为效果 |
| --- | --- | --- |
| 留空 | 留空 | 全部按原名转存；若任务关联 TMDB 且开启 Guessit，则自动智能识别改名 |
| 填写 | 留空 | 仅筛选模式：只转存符合 pattern 的文件，保留原文件名（或填 $ 魔法词自动改名） |
| 填写 | 填写 | 筛选 + 重命名模式：命中后按 replace（支持 \1 与魔法变量）重命名转存 |

### 正则入门速查（小白记住这 10 个符号够用 90% 场景）

| 写法 | 含义说明 | 典型例子 |
| --- | --- | --- |
| . | 匹配任意单个字符 | a.c 可匹配 abc、a1c |
| \d | 匹配单个数字（0-9） | \d\d 匹配 01、12 |
| + / * / ? | 前项重复：1次以上 / 0次以上 / 0或1次 | \d+ 可匹配 3、42、100 |
| .* | 任意长度的任意内容（最常用万金油） | 第.*集 匹配「第3集」「第12集」 |
| ( ) | 捕获分组：存下括号内匹配值供 replace 用 \1 取出 | 第(\d+)集 → replace 里 \1 即集数 |
| [ ] | 方括号内字符任选其一 | [Ee]p 匹配 Ep 或 ep |
| (a\|b) | 多选一分支匹配 | \.(mp4\|mkv) 匹配 .mp4 或 .mkv |
| ^ / $ | 限定开头 / 限定结尾 | \.mp4$ 表示严格以 .mp4 结尾 |
| \. | 匹配真实点号（. ( ) [ ] 在正则中须加反斜杠转义） | \.mp4 匹配 .mp4 |
| ^(?!.*词) | 负向零宽断言：排除含某个词的文件 | ^(?!.*预告).* 排除一切带「预告」的文件 |

> **💡 提示 · 完整解剖示例：庆余年 第03集.mp4 → E03.mp4**  
> pattern 填 第(\d+)集.*\.(mp4|mkv)，replace 填 E\1.\2 → 第一个括号抓到 03（即 \1），第二个括号抓到 mp4（即 \2），改名结果直接成为 E03.mp4。改完正则强烈建议先点编辑页「预览」或「设置 → 重命名规则 → 测试正则」！

---

<a id="wiki-magic"></a>
## 02. 内置魔法规则（$） · 11 个魔法变量 · 五大实战示例

> 所属分组：**✨ 正则与魔法重命名**

不想从零写正则？直接在 pattern 填入内置规则 key（replace 留空）即可一键套用；或只写简单 pattern 搭配 replace 中的魔法变量，由系统从原文件名智能抽出季集/期号/日期/递增序号。

- 自定义扩展：除了 5 个内置 $ 规则，在「设置 → 重命名规则」中还可以覆盖官方规则或新建自定义规则（自定义 key 必须以 $ 开头）。
- 递增序号 {I}/{II}/{III} 智能续编：系统不仅从 1 递增，还会先读取目标目录已存在文件的最大序号并接着往下编排，不会每次运行从 01 撞名覆盖。

### 官方 5 大内置魔法规则（pattern 填 key，replace 留空）

| 规则 key | 名称 | 作用逻辑 | 实测样例 |
| --- | --- | --- | --- |
| $TV_REGEX | 剧集集数（SxxExx） | 提取原文件名季号与集数，洗成「S01E02.扩展名」精简格式 | 败犬女主.S02E03.1080p.mp4 → S02E03.mp4 |
| $TV_MAGIC | 通用视频命名 | 匹配所有常见视频，改为「任务名.SxxEyy.扩展名」（缺季号默认 S01） | 第3集.mp4 → 任务名.S01E3.mp4 |
| $SHOW_MAGIC | 综艺期数命名 | 专抓「第x期」并自动过滤纯享/加更/抢先/预告，序号自动递增 | xx综艺第5期上.mp4 → 任务名.S01E06.第5期上.mp4 |
| $SHOW_PRO | 综艺期数命名（含日期） | 类似 $SHOW_MAGIC 并保留 8 位播出日期：序号.任务名.日期.第y期 | xx综艺20240102第5期.mp4 → 06.任务名.20240102.第5期.mp4 |
| $BLACK_WORD | 黑名单过滤（不改名） | 跳过含「纯享/加更/超前企划/训练室」等杂件，仅原名转存正片 | 第1期纯享版.mp4 跳过；正片第1期.mp4 原名转存 |

### replace 可用魔法变量全表（11 个，提取不到时除 {SXX} 外均为空）

| 变量 | 提取含义 | 输出样例 |
| --- | --- | --- |
| {TASKNAME} | 当前追剧任务的名称 | 任务名「庆余年」 → 庆余年 |
| {EXT} | 文件扩展名（不带点号） | abc.mp4 → mp4 |
| {CHINESE} | 文件名第一段连续 2 个以上的中文字符 | EP01庆余年.mp4 → 庆余年 |
| {DATE} | 日期（自动补全为 8 位数字） | 1.2期.mp4 → 20260102 |
| {YEAR} | 四位发行/播出年份 | 2024.EP01.mp4 → 2024 |
| {S} | 纯季号数字（不带 S，找不到为空） | S02E03 → 2 |
| {SXX} | 标准两位季号（带 S 前缀，无季号默认 S01） | S02E03 → S02；无季号 → S01 |
| {E} | 集数或期数数字（兼容 E12 / EP12 / 第12集） | 第12集 → 12 |
| {PART} | 分段标记（上 / 中 / 下） | 第5期上 → 上 |
| {VER} | 版本标记（xx版） | 精编版 → 精编版 |
| {I} / {II} / {III} | 接续目标目录已有序号的递增编号（位数=I个数） | {II} → 01、02、03… |

### 可直接套用的实战示例

- **1. 仅筛 mp4 不改名**
  ```text
  pattern: \.mp4$    replace: (留空)
  ```
  - 说明：只转存 .mp4，原名保留
- **2. 排除预告与花絮**
  ```text
  pattern: ^(?!.*预告)(?!.*花絮).*\.(mp4|mkv)$    replace: (留空)
  ```
  - 说明：同时剔除预告片与花絮
- **3. 「第x集」转标准剧集格式**
  ```text
  pattern: .*第(\d+)集.*\.(mp4|mkv)    replace: {TASKNAME}.S01E\1.\2
  ```
  - 结果：`庆余年 第3集 4K.mp4 → 庆余年.S01E3.mp4`
- **4. 零捕获组全靠魔法变量**
  ```text
  pattern: .*\.(mp4|mkv)$    replace: {TASKNAME}.{SXX}E{E}.{EXT}
  ```
  - 说明：季号、集数、扩展名全由系统自动提取
- **5. 综艺接续递增期号**
  ```text
  pattern: $SHOW_MAGIC (留空replace) 或 replace: {TASKNAME}.S01E{II}.第{E}期{PART}.{EXT}
  ```
  - 说明：{II} 会接续网盘目标目录已有最大序号往后排

---

<a id="wiki-tmdb"></a>
## 03. TMDB 智能重命名 · 23 项模板变量与 Guessit 兜底机制

> 所属分组：**✨ 正则与魔法重命名**

TMDB（The Movie Database）驱动海报墙、影视发现与智能改名。在「设置 → TMDB 设置」配置 API Key、语言（默认 zh-CN）、海报语言、是否启用 Guessit 兜底及全局模板。

- Guessit 兜底触发四条件（须同时满足）：① 任务已关联 TMDB 条目；② 任务未配置 pattern 和 replace；③ 全局「启用 Guessit 兜底重命名」开启；④ 当前文件为视频文件（字幕等非视频保持原名）。
- 命名优先级顺序：配置了正则 → 严格走正则 ＞ 未配置正则 + 关联 TMDB → Guessit 抽季集 + TMDB 本地化标题 ＞ 未配置正则 + 未关联 TMDB → 原名转存。
- 缺省后缀兜底：自定义 TMDB 模板里即便忘了写 {ext}，后端在拼接结果时也会自动把原文件扩展名补到末尾。若 Guessit 与 TMDB 均无法定位季号，则尝试季列表映射，仍未知时稳妥保留原名。

### TMDB 23 个媒体模板变量完整参考

| 变量名 | 来源与含义 | 输出样例 |
| --- | --- | --- |
| {title} / {title_dot} | TMDB 本地化片名（_dot 将空格转为点号） | 庆余年 / 庆余年.第二季 |
| {season} / {episode} | 两位补零季号 / 集号 | 02 / 03（配合 S{season}E{episode}） |
| {season_num} / {episode_num} | 不补零纯季号 / 集号数字 | 2 / 3 |
| {year} / {ext} | 上映年或首播年 / 带点号的扩展名 | 2024 / .mkv |
| {orig} / {orig_base} / {orig_base_dot} | 原始完整文件名 / 无后缀基名 / 空格转点基名 | 庆余年.S02E03.1080p |
| {screen_size} / {source} | Guessit 识别的分辨率 / 片源媒介 | 2160p / Web |
| {video_codec} / {audio_codec} | 视频编码 / 音频编码 | H.265 / DDP5.1 |
| {audio_channels} / {release_group} | 声道数 / 压制发布组 | 5.1 / FRDS |
| {container} / {language} / {subtitle_language} | 封装容器 / 音轨语言 / 字幕语言 | mkv / 中文 / 简中 |
| {other} / {tags} / {tags_dot} / {tags_space} | HDR/DV 标签 / 多标签按点号或空格拼接 | HDR / 1080p.Web.H.265 |

### TMDB 5 套实战命名模板效果

| 场景模板名 | 模板写法 | 实际生成结果 |
| --- | --- | --- |
| 标准剧集（默认） | {title}.S{season}E{episode}{ext} | 庆余年.S02E03.mp4 |
| 剧集带分辨率 | {title}.S{season}E{episode}.{screen_size}{ext} | 庆余年.S02E03.1080p.mp4 |
| 剧集带完整标签 | {title}.S{season}E{episode}.{tags_dot}{ext} | 庆余年.S02E03.1080p.Web.H.265.mp4 |
| 电影（默认） | {title_dot}.{year}{ext} | 流浪地球.2.2023.mp4 |
| 电影带分辨率 | {title_dot}.{year}.{screen_size}{ext} | 流浪地球.2.2023.2160p.mp4 |

---

<a id="wiki-drama"></a>
## 04. 追剧订阅、6 大搜源短路、v2.37.7 完结口径与完结自删

> 所属分组：**🧲 自动追剧与搜源**

支持贴链接转存或「只填剧名留空链接」开启自动搜源；v2.37.7 精确区分 TMDB 状态与真实转存进展，绝不误停等待补链的零链接电影或未追齐剧集。

- 6 大搜源通道：聚影（juying）、RE0（re0.me）、自建 CloudSaver、PanSou、Torznab（Prowlarr/Jackett）、Magnet RSS（DMHY/Nyaa/AcgnX）；poly/HDHive/聚影/RE0 均支持每日 08:17 自动签到。
- CloudSaver 25s 长读与 60s 短熔断（v2.37.7）：CLOUDSAVER_TIMEOUT 从 8s 放宽至 25s（支持 CLOUDSAVER_READ_TIMEOUT_SECONDS=3..120 覆盖），自建源 cloudsaver/pansou 异常熔断窗口由 10 分钟缩短为 60s。
- 精准 subscription_completed 口径（v2.37.7）：电影必须 TMDB Released 且实际转存/成功入库过才归入「已完结」，否则显示「已上映」留在「进行中」；剧集需 TMDB 完结且 drama_update_progress.is_latest=True（否则显示「全集已出」）；「停止已完结」按钮通过 evaluate_drama_task_completed() 二次把关绝不误停。
- 完结自删任务（auto_delete_on_complete）：勾选后，当剧集追至最新一集并完结（或电影实际转存完毕）且通知、联动同步与工作流钩子全部收尾，系统自动删除该追剧任务卡片（保留网盘文件与本地 .strm）。
- 换链多维质量守门：自动换源时比对新旧源集数、体积与「沉浸版第N期」识别，拦截缩水劣质链并保留结构化 diff，支持 POST /api/tasks/{id}/shareurl/rollback 一键回滚。

### 追剧任务与搜源高频设置

| 字段 / 环境变量 | 作用含义 | 默认值 / 推荐 | 注意事项 |
| --- | --- | --- | --- |
| subscription_completed | 追剧订阅是否真正在本地/网盘完结 | Released+已转存 / 剧集已追齐 | 未实际转存的电影显示「已上映」不被误停 |
| auto_delete_on_complete | 订阅完结后自动删除追剧任务卡片 | 默认关（新建/编辑抽屉可勾） | 覆盖手动运行/▶流式运行/批量/停止已完结全入口 |
| drive_scopes | 搜索源生效网盘作用域（请求前短路） | 聚影/RE0/Torznab 默认 ["115","magnet"] | 未开启对应网盘直接 0 请求跳过，设置可一键恢复默认 |
| CLOUDSAVER_READ_TIMEOUT_SECONDS | 自建 CloudSaver 搜索读超时上限 | 25（范围 3..120 秒） | 并发搜 TG 频道不再轻易 8s 超时，自建源 60s 短熔断 |

---

<a id="wiki-organize"></a>
## 05. 云盘 / 本地监控整理 · 三阶识别 · 四布局 · 洗版与后处理链

> 所属分组：**🗂️ 监控整理与后处理**

把网盘暂存文件夹（如 /转存目录）或宿主机本地硬盘目录交由监控源定期扫描，经过「规则 → TMDB → AI」三阶识别与分类命名，经 dry_run 核对无误后 apply 归档，再自动触发 strm → nfo → refresh → notify。

- 两类监控源：source_type=account 监控网盘目录（以 fid 寻址）；source_type=local 监控容器内 /media 本地目录（推荐 compose 挂载 :ro 只读，超过大盘遍历上限 MONITOR_MAX_WALK_DIRS 会显式回显截断状态）。
- 三阶识别 + 90 天双层缓存：① 规则阶清洗字幕组、4K/x265 杂词并抽标题/年份/季集（路径先验自动忽略 match={} 兜底规则与「未分类」）；② TMDB 匹配命中后落入 90 天 identify_cache（仅存 TMDB 不固化 AI）；③ 置信度 < 0.6（MONITOR_AI_MIN_CONFIDENCE）进 needs_confirm 右侧抽屉人工纠正。
- 安全执行铁律：同一整理任务必须先至少有一次成功的 dry_run 预演记录（代码硬校验），才允许切换到 apply 真移动；move_files 后调用 verify_move_landed() 核验 115 / 阿里云盘 / 夸克真实落盘。
- default 分类规则与日韩剧（v2.37.7）：首次访问自动初始化电影 4 组与剧集 9 组分类规则，其中第 7 条名称与目录自 v2.37.7 起统一为「日韩剧」（电视剧/日韩剧），绝不覆盖老用户自定义规则。

### 4 种目录布局（dir_layout）实测对比（作品「驯龙高手 (2010)」）

| dir_layout | 相对路径结构 | 生成示例路径 |
| --- | --- | --- |
| auto（默认） | [分类, 作品, 季] | 电影/外语电影/驯龙高手 (2010)/驯龙高手 (2010).mkv |
| flat | [作品, 季] | 驯龙高手 (2010)/驯龙高手 (2010).mkv |
| source | 保留源目录相对结构 | 电影/外语电影/驯龙高手 (2010).mkv |
| keep_category | [源第一层或分类, 作品, 季] | 电影/驯龙高手 (2010)/驯龙高手 (2010).mkv |

### 整理执行、洗版与四步后处理链参数

| 配置项 | 可选值 / 固定顺序 | 行为细节 |
| --- | --- | --- |
| action_type | move / rename | move 跨目录归档；rename 原地仅改文件名（目录/模板置灰不生效） |
| conflict_policy | skip / replace / coexist / redundant | skip 跳过；replace 覆盖；coexist 改名共存；redundant 移入 /冗余 |
| dedupe_policy | off / keep_best（自动洗版） | 按 分辨率 > 体积 > 更新时间 择优保留高画质，淘汰项落盘可查原因 |
| variety_episode_mode | standard / per_file | 综艺「有期号按期号、没期号按组内稳定序号」，per_file 防上下期合集 |
| post_actions | strm → nfo → refresh → notify | 每步独立 try/except 互不阻断；NFO 落本地 /strm 侧写 movie.nfo/tvshow.nfo/单集.nfo；刷库支持 Emby/Plex/飞牛 |

---

<a id="wiki-dl2"></a>
## 06. 纯 Python /dl2/ 8 盘播放引擎、原生 CAS 秒传与 .cas 容灾

> 所属分组：**⚡ 302 播放与 CAS 秒传**

自 v2.33.0 起已彻底移除 84 MB 闭源 Go /app/dl302 与 :9000/:9001 端口，由纯 Python Uvicorn + Nginx 双进程承担所有 302 跳转、8 MiB 窗口反代、原生 CAS 与 115/天翼流式上传。

- 5 盘真 302 直连（/dl2/189, 115, 139, 123, aliyun）：服务端直出 HEAD 200 OK + Content-Length 消除 S3 403；天翼 >950 MiB 自动切 getFileInfo.action；115 按播放器 UA 分桶缓存直链；开放 POST /api/dl2/resolve 默认脱敏返回直链与过期时间。
- 3 盘 8 MiB 窗口流式反代（/dl2/quark, uc, guangya）：将无 Range / 开放式 bytes=N- 改写为上游 8 MiB 连续分段循环拉取绕过 100 KB/s 限速，中途 401/403 无感续链，配合片头 2 MiB + 片尾 1 MiB 内存快缓（128 MiB），拖动不卡。
- Native CAS 引擎参数：CAS 文件生成目录（如 /cas，留空禁用）、CAS 并发 Worker（1-32，默认 4）、STRM 扫描路径（复用各盘配置）与 fast_compute（优先命中本地 WAL 哈希缓存 cas_hash_cache 零下载；未中时单遍流式同步算出 5 种哈希，绝不落盘大视频）。
- .cas 多源故障转移 & 跨盘搬运：data/cas_store/ 下 1.3 KB .cas 清单通过 /dl2/cas/<rel_path> 调度播放时按「真 302 优先 → 备盘切源」；夸克→天翼/115 跨盘搬运先查指纹零下载秒传，未中走天翼 10 MiB 分片直传或 115 ECDH 4.0 + OSS 顺序分片直传。

### STRM 生成参数全表（「设置 → 302 代理」）

| 参数项 | 核心作用 | 配置建议 |
| --- | --- | --- |
| 开启生成 STRM | 巡检/整理完成后自动对账生成 .strm（几十字节） | 开启；目录为空时自动回退读账号缓存路径 |
| 包含 CAS 文件目录 | 额外扫描 /cas 生成目录为 .cas 补充生成 STRM | 搭配 CAS 多盘容灾播放时勾选 |
| 源优先级 | 视频优先 vs CAS 优先 | 常规用「视频优先」；重度多盘热备切用「CAS 优先」 |
| 生成模式 | 自动（统一 /dl/auto）vs 独立（按账号一级目录） | 同片跨号建议「自动」；多号隔离或按盘区分选「独立」 |
| STRM 生成目录 | .strm 与 NFO/海报落地根目录（默认 /strm） | Emby / Jellyfin / 飞牛容器必须挂载同一宿主机目录 |
| 前缀 URL | 写入 .strm 首行的播放入口前缀 | 务必填 http://<宿主机IP>:<WEB_PORT>（切勿填 127.0.0.1 或 5225） |

### Emby / Jellyfin / 飞牛透明反代参数说明（可选插件）

| 参数项 | 含义说明 | 注意事项 |
| --- | --- | --- |
| REVERSE_PROXY_302_ENABLED | 是否启动纯 Python 反代插件监听 5225 | v2.33 起默认 0 关闭（零开销）；需透明劫持客户端再设为 1 |
| 系统类型 / 目标地址 | 飞牛（响应改写） / Emby & Jellyfin（下载 302 拦截） / 透传 | 目标填写实际媒体服地址如 http://192.168.1.100:8096 |
| 监听端口 / 路径偏移 | 开放给播放器直连的反代端口（默认 5225）与子路径偏移 | 仅使用透明反代连客户端时访问 5225；.strm 本身严禁填 5225 |
| 内网网段（CIDR） | 每行一个 CIDR 网段，全局所有反代目标共享 | 客户端 IP 命中内网网段时直连目标服务、自动绕过 302 |

---

<a id="wiki-drives"></a>
## 07. 网盘三路径区别 · 全流程扫码短信 · 软删隔离与 115 回收站

> 所属分组：**☁️ 网盘账号与 115 离线**

80% 的播放 404 或同步错目录都源于没分清「缓存路径」与「STRM 扫描路径」。此外本节还详解各大网盘扫码/短信认证方式以及防误删回收站机制。

- 手机号短信 + 二维码扫码全打通：夸克与 UC（v2.37.13 升级 api.open.uc.cn 官方网页扫码）均支持「网页扫码登录」直接拿到完整网页 Cookie；115 支持 8 端型二维码；天翼、中国移动 139（自动换取 Authorization）、光鸭均支持直接在「添加/编辑网盘账号」抽屉内发短信登录；123 云盘使用账号密码或 Authorization 登录；天翼账密登录触发二次风控时自动弹短信/图形码窗口。
- 删除语义分级保护：夸克、UC、阿里云盘、115 删除默认进入各自原生回收站（支持页面还原；v2.37.6 起 115 原生对接 /rb / /rb/revert / /rb/secret_del 支持每日 03:15 按保留天数及可选 6 位安全密钥定时清空）；v2.37.10~v2.37.12（D-51）起天翼云盘既保留 /_回收/YYYY-MM-DD/ 30 天软删隔离区防误删，也支持在回收站弹窗切换查看官方原生回收站、确认彻底删除及每日 03:15 定时清空。

### 账号编辑页三个容易混淆的路径配置对比

| 路径参数 | 实际职责 | 影响的功能范围 |
| --- | --- | --- |
| 缓存路径 (lsdir_cache_path) | 网盘目录缓存 ls_dir 扫描根 & 同步任务默认目标根 | 同步任务、追剧联动、目录浏览、秒传/去重判断 |
| STRM 扫描路径 (strm_scan_path) | STRM 与 CAS 生成扫描目录（支持逗号分隔多目录）；首行作 302 代理基路径 | STRM 生成、CAS 生成、302/dl2 相对路径解析 |
| 302_path（历史旧参数） | 已废弃！仅在缓存路径完全留空时做兼容回退 | 新配置请彻底留空勿用 |

> **⚠️ 注意 · 新手最常见路径踩坑 & 夸克/UC TV 凭据限制**  
> ① STRM 扫描路径的第一行会被用作 302 基路径，若缓存路径不在其下，播放解析会拼错前缀——建议两项填完全一致（例如同填 /媒体库）！② 夸克与 UC 仅凭旧 TV 扫码 Token 无法做目录整理与代理切片，系统会自动跳过仅 TV 凭据账号以防生废 .strm，请直接在网页端使用「网页扫码」获取完整 Cookie（存量 UC TV 卡片也支持一键升级扫码）。

---

<a id="wiki-offline-tg"></a>
## 08. 115 磁力/直链离线（v2.37.8） · 广告清洗 · Telegram 双模监控

> 所属分组：**🤖 AI、TG 与扩展插件**

v2.37.8（D-39）起 115 离线下载不再局限于磁力链接！正式按账号能力放开 HTTP(S)、ed2k、FTP 直链并内置防 SSRF 拦截；搭配 115 离线去广告、Torznab 订阅及 Telegram Bot / 个人号监控打造无人值守抓链流水线。

- v2.37.8 ~ v2.37.9（D-39）分盘离线协议矩阵：115 账号（Cloud115Adapter）声明支持 magnet / http / https / ed2k / ftp 5 类协议，query_offline 兼容 info_hash 与 URL 回退匹配；validate_offline_url() 自动拦截空主机、含空白字符以及 localhost / 回环 / 链路本地 / 私有内网段 (10/8, 172.16/12, 192.168/16) / *.local SSRF 地址（400 OFFLINE_URL_INVALID）；仅支持磁力的盘维持 OFFLINE_MAGNET_REQUIRED。
- Torznab & Magnet RSS 订阅：对接 Prowlarr / Jackett 或 DMHY / Nyaa / AcgnX RSS，支持正则标题、体积上下限过滤与 info_hash 历史去重，每 30 分钟自动提交 115 离线。
- 115 离线智能广告过滤：离线完成进入整理前，自动清理推广扩展名（.apk/.exe/.url/.torrent/.html）、推广关键词、小体积广告片头、小型宣传 .txt 与空广告目录；白名单严格保护 .srt / .ass / .ssa / .vtt / .nfo 绝不误删，支持 dry_run 预览。
- Telegram 机器人 + MTProto 个人号（/telegram）：v2.37.13 起 Bot 自动回退系统全局出站代理、提供 getMe + sendMessage 双步诊断与 Tab 4「运行与诊断日志」，主菜单升级为 10 键 5 行控制台（支持 /ai 多轮智能体对话与 inline 一键审批 ✅/❌）；MTProto 个人号基于 Telethon 完整保留 session_string，支持私密群组与频道实时监控。

### 离线下载协议支持与校验规则（v2.37.8）

| 账号 / 类别 | 支持协议（offline_supported_schemes） | 异常错误码 |
| --- | --- | --- |
| 115 网盘 (115) | magnet:? / http:// / https:// / ed2k:// / ftp:// | 非法或回环/内网地址 → 400 OFFLINE_URL_INVALID |
| 其他仅磁力离线网盘 | magnet:?（纯磁力） | 提交非磁力链接 → 400 OFFLINE_MAGNET_REQUIRED |
| 不支持离线网盘 | — | 提交离线 → 400 OFFLINE_UNSUPPORTED |

---

<a id="wiki-agent-plugin"></a>
## 09. 内置 AI 智能体（24 工具） · 工作流 · 自定义 Python 插件开发与 5 层护栏

> 所属分组：**🤖 AI、TG 与扩展插件**

可通过「AI 助手（/agent）」或顶栏悬浮抽屉对话调用 24 项系统能力，也可通过可视化工作流或「设置 → 插件管理」下载模板上传自己的 Python 扩展。

- AI 智能体 24 项真实工具 & Telegram/企微双向远程调度：支持在 Web /agent、Telegram Bot（/ai 命令与 inline 按钮审批）或企业微信自建应用（v2.37.13 新增纯 Python WXBizMsgCrypt 加密回调，零新依赖）远程调起 24 项工具，涵盖监控整理、库内重整、STRM 刮削/三方对账、/dl2/ 与 CAS 试算、跨盘搬运、追剧审批与 11 项系统自检。
- AI 三档安全审批：① read 只读查询与 dry_run=true 始终自动执行；② medium 常规写入（刷缓存/建 STRM/刮削/重命名整理/不删源搬运）可在设置选自动或确认；③ high 高危删除（删片源、搬运删源）强制弹窗人工点击「批准执行」并写审计日志。
- 自定义插件开发规范：文件名小写字母/数字/下划线（如 my_webhook.py），顶层主类大驼峰（如 MyWebhook），至少实现 task_before / run / task_after 之一；default_config 每行结尾 # 注释自动生成前端配置表单字段，键名含 token/password/secret/cookie 自动加密脱敏；持久化于 data/custom_plugins/ 升级保留。
- 可视化工作流编排（/workflows）：拖拽串联 9 大模块（扫盘/搜源/转存/整理/STRM/NFO/刷库/CAS/通知），内置 6 层防死循环护栏、10 分钟僵尸锁回收与 lsdir 等待超时平滑降级 partial 继续走后续 STRM。

### 自定义 Python 插件 5 层防崩溃/防爆破护栏

| 防护层级 | 具体拦截与隔离机制 | 可配环境变量 |
| --- | --- | --- |
| 1. 权限与全局开关 | 仅超管可上传/删除；新插件默认禁用；禁覆盖删除内置核心插件 | ALLOW_CUSTOM_PLUGIN_UPLOAD=0 一键锁死 |
| 2. 静态 AST 扫描 | 拦截 subprocess/ctypes/pty/multiprocessing/eval/exec/os.system/shutil.rmtree 及死循环（单文件≤256KB） | 导入超 10 秒自动回滚 |
| 3. 超时与线程池 | 单次钩子限 30s，独立 4 线程池执行不拖死主服务或调度器 | CUSTOM_PLUGIN_TIMEOUT_SEC=30 |
| 4. 频控与外联校验 | 单插件 30 次/分钟（上传 10 次/分），保存配置校验 Webhook URL 合法性 | CUSTOM_PLUGIN_MAX_CALLS_PER_MIN=30 |
| 5. 异常隔离与熔断 | 单插件报错不连累主任务；连续报错/超时 5 次自动置 circuit_open 禁用 | 修复代码后手动启用即复位 |

---

<a id="wiki-cache-notify"></a>
## 10. 三类本地缓存 · TMDB 定时刷新 · 18 种通知渠道与 OpenList 对接

> 所属分组：**⚙️ 缓存、通知与搜索配置**

系统精细管理本地图片、分享链接与 TMDB 三类缓存降低上游请求次数，同时内建 18 种通知渠道、静默聚合推送以及 OpenList / 自建搜源对接。

- TMDB 缓存页三大子标签：①「缓存列表」按类型/状态筛选强制刷新、调单条 TTL 或删除；②「工具」支持刷新任务关联缓存、清理冷数据、按 tmdb_id 快速排障定位；③「定时刷新」按 crontab（默认 0 */6 * * *）运行并限制单次最多刷新条数、默认勾选「仅刷新任务关联条目」减少无效请求。
- 转存设置关键选项：「跳过已转存历史」勾选后自动略过历史成功记录避免重复转存；CAS 复制下载模式可选流式（0，不占本地盘边下边传）或下载（1，先落盘再上传，适合弱网稳传）。
- 资源搜索 source 对接：内置聚合网络搜索（net，开启即用）、自建 CloudSaver（填地址+账密，v2.37.7 支持 25s 长读）、盘搜（pansou）、聚影（juying，个人 Key v2.37.11 启用单并发串行、2.5–4.0s 间隔、40 次/小时与 1/2 详情低频保护）、RE0（re0.me）。
- OpenList（原 AList）对接：填写服务地址（如 http://localhost:5245）及后台「用户」页签获取的 Token 后，同步任务即可将媒体文件直接双向同步到 OpenList 挂载的任意网盘存储。

### 「设置 → 缓存管理」三类本地缓存详情

| 缓存分类 | 缓存数据内容 | 可控参数与工具 |
| --- | --- | --- |
| 代理图片缓存 | 影视发现海报名图经服务端代理后的本地磁盘缓存 | TTL 有效期、单文件上限、总容量上限；「清理过期」「一键清空」 |
| 分享链接缓存 | 各网盘分享链接解析出的 pwd_id / stoken 等凭证缓存 | TTL、容量上限；支持按单条链接定向清理防风控 |
| TMDB 元数据缓存 | 片名、简介、播出日历、下一集状态、季数与海报信息 | 单条 TTL、定时刷新 0 */6 * * *、冷数据保留天数自动清理 |

### 「设置 → 通知配置」18 种支持渠道总览

| 渠道分类 | 内置支持平台（支持失败 3 次退避重试 + 120s 去重 + 静默聚合） |
| --- | --- |
| 手机推送 (6种) | Bark（iOS）、PushPlus、Server 酱、PushDeer、PushMe、WxPusher |
| IM 机器人 (8种) | Telegram、钉钉、飞书、企业微信（机器人/应用）、go-cqhttp（QQ）、DoDo、微加机器人 |
| 自建 / 通用 (4种) | SMTP 邮件、Gotify、Ntfy、自定义 Webhook（URL 与 Body 支持 $title / $content 占位符），外加浏览器 PWA Web Push |

---

<a id="wiki-cron"></a>
## 11. 5 段式 Crontab 定时表达式语法、常见例表与 24h 调度日历

> 所属分组：**⚙️ 缓存、通知与搜索配置**

系统内建全局追剧调度、监控轮询、TMDB 缓存刷新、115 回收站清空与凌晨自动备份均采用标准 5 段式 crontab 表达式，且自动携带错峰与随机抖动。

- 语法结构（空格分隔）：分钟(0-59) 小时(0-23) 日(1-31) 月(1-12) 星期(0-6，0=周日)。
- 通配符号说明：* 表示“每”；*/6 表示“每隔 6 个单位”；1,3,5 表示枚举多个时间点；9-18 表示连续闭区间。
- 内置 24 小时调度日历（/scheduler）：自动统计全站任务分钟分布并绘制热力条；当同一分钟内挤满 ≥3 个任务时自动高亮黄色冲突提醒，工作流推荐用 8,38 * * * * 错开整点。
- 全站时间严格对齐 UTC 存储、Z 后缀接口返回、前端按 Asia/Shanghai 本地时区自动转换展示。

### 高频 Crontab 推荐写法对照表

| 表达式 | 含义与执行节奏 | 推荐应用场景 |
| --- | --- | --- |
| 0 */2 * * * | 每隔 2 小时整点触发一次 | 推荐作为连载新剧/番剧全局追更频率（低风控） |
| 8,38 * * * * | 每小时的第 8 分和第 38 分执行 | 工作流编排器推荐错峰周期 |
| 0 8 * * * | 每天上午 08:00 执行（聚影/RE0/HDHive 为 08:17） | 每日网盘签到与资源站打卡 |
| 0 9,21 * * * | 每天 09:00 和 21:00 各跑一次 | 早晚双检轻量追剧 |
| 0 */6 * * * | 每隔 6 小时执行一次（0/6/12/18点） | TMDB 缓存定时更新剧集状态 |
| 50 4 * * * | 每天凌晨 04:50（115 回收站清扫默认 03:15） | 系统日常快照自动备份（Asia/Shanghai） |

---

<a id="wiki-ops-security"></a>
## 12. 12 表加密 · D-12 媒体库健康方案 B · 双库迁移与 11 项系统自检

> 所属分组：**🛡️ 安全、双库与运维排障**

生产级安全、可观测与运维体系：从 Fernet 凭据健康审计、分辨率分档媒体库巡检，到 SQLite → MySQL 8.0 无损迁移与 11 项一键系统诊断。

- 全站 12 表 Fernet 加密与 secrets.json：所有网盘、TMDB/AI Key、TG Session、通知与插件凭据均加密存库；「凭据健康」支持静态体检、「一键加密存量明文」（前置含密钥强制备份）及损坏密文精确标行清理（注意：每日 04:50 默认备份故意不含 secrets.json，请额外单独留存一份 secrets.json！）。
- D-12 媒体库健康巡检（方案 B，v2.37.6）：自动解析 5 类 mediainfo 宽高按 UHD(≥2000p)/FHD(≥1000p) 电影 8 / 剧集 4 Mbps、SD(<1000p) 电影 3 / 剧集 2 Mbps（均支持 LIBRARY_HEALTH_* 环境变量覆盖）；支持全局忽略 LIBRARY_HEALTH_IGNORE_GLOBS 与库根 .healthignore（支持 ! 反选）；缺 mediainfo 入 quality_unknown（info 仅提示），selfcheck 仅当 severe > 0 才报 WARN。
- 三方实时对账 & 库内重整：支持「网盘缓存 ↔ 本地 .strm ↔ Emby/Plex/飞牛」异步对账导出 CSV 与一键修复；乱库可用「库内重整（/tools/library-repair）」异步有界线程池预览重整，不满意支持历史批次一键整批回滚。
- SQLite vs MySQL 8.0 无损迁移：单容器 SQLite WAL 已带写门心跳重试（8s 等待超限返 503 DB_BUSY 保库安全）；大库高并发切换到 deploy/cloudautostrm-mysql.compose.yaml 后，运行容器内 /app/migrate-to-mysql.sh --dry-run → -y 即可整库迁移。

### 日常运维必看检查表

| 运维维度 | 路径 / 命令 | 健康基准与关键注意 |
| --- | --- | --- |
| 一键全量自检 | 运行日志与运维 → 系统自检 (11 项) | 涵盖静态门禁 / API 冒烟 / 账号 STRM 三方对账 / 数据库完整性与密钥体检 |
| .strm 批量迁移 | 302 代理 → STRM 前缀迁移向导 | 换 NAS IP 或端口先预览再替换，自动先打包 ZIP 备份且不重扫网盘 |
| 媒体库健康与 MediaInfo | LIBRARY_HEALTH_* & 一键补齐 | v2.37.13 新增从 Emby MediaSources 零流量一键补齐 *-mediainfo.json 与低频探测缺失项；支持 .healthignore 区分「需处理」与「仅提示」 |
| 出站代理作用域 | 设置 → 出站代理（HTTP/SOCKS5） | 支持按 TMDB / TG / 聚影 / RE0 独立勾选走代理，内网 IP 自动直连 |

---
