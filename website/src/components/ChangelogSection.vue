<script setup lang="ts">
import { ref } from 'vue'
import { History, Sliders, ChevronDown } from 'lucide-vue-next'

const showAllVersions = ref(false)

const releases = [
  {
    version: 'v2.60.2',
    tag: '全 10 盘协议与限流对齐 · 189 批量失败校验 · 139/光鸭双进程 Token 刷新锁',
    title: '全 10 盘协议、限流与双进程 Token 刷新锁防坑热修〔天翼 189 批量失败校验与反转义 + 189/139/123 时间戳横向对齐 + 夸克/UC HTML 实体反转义 + 百度 31034 及高频限流精准接入 + 139 CDN e/exp 过期解析 + 139/光鸭跨进程刷新锁〕（零新迁移 · OpenAPI 511 路由 · 吞错 0/0）',
    highlights: [
      '189/139/123 时间戳横向对齐 + 189 批量失败防吞 + 夸克/UC/189 文件名反转义：三盘统一拒收 <=0 并按 UTC+8 转换及 13 位毫秒除 1000，189 删除/移动/转存显式校验 failedCount 杜绝伪绿，三盘文件名统一 html.unescape() 对齐路径查找',
      '百度 31034 限流 + 139 CDN e/exp 解析 + 139/光鸭跨进程刷新锁：接入百度 31034/110 及高频限流词元精准归类，支持短效直链 e/exp 过期缓冲收紧，139 与光鸭补齐 token_refresh_lock_context 跨进程分布式锁实现全 10 盘双进程零竞态',
    ],
  },
  {
    version: 'v2.60.1',
    tag: '全三端打通「我的自定义模板方案」· 消除高级正则双入口 · CAS 404 秒传零长 DB 占用',
    title: '全三端打通「我的自定义模板方案」（追剧/分享预览/监控整理/手动整理）+ 彻底消除设置页与整理端高级正则双入口 + 清零 v2.60.0 终审两项后端微优化（零新迁移 · OpenAPI 511 路由 · 吞错 0/0）',
    highlights: [
      '全三端打通自定义命名模板：追剧弹窗、分享预览、监控整理弹窗与手动整理抽屉统一接入「我的自定义模板方案」，增删改实时联动失效缓存，预览与执行 100% 一致',
      '消除高级正则双入口 + 后端两项微优化：设置页仅在存在历史自定义正则或深链访问时按需显示兼容维护区；修正 stream-cache-stats 配置覆写顺序，CAS 404 按需秒传网络 I/O 彻底脱离 DB 连接占用',
    ],
  },
  {
    version: 'v2.60.0',
    tag: 'STRM 首播秒开（MediaInfo 预探测 + :8097 深度升级）· 按账号自定义冗余目录 · 三波次开机编排 · CAS 404 自愈',
    title: 'STRM 全平台客户端首播秒开优化（自动增量 MediaInfo 预探测 + :8097 反代默认 auto & WebSocket 转发 + 三层片头缓存）+ 按云盘账号自定义整理冗余目录 + 三波次轻量开机编排 + CAS 副本 404 自愈与防孤儿关联（OpenAPI 511 路由 · 吞错 0/0）',
    highlights: [
      'STRM 首播秒开三层协同：PostIngestPipeline 接入自动增量 MediaInfo 预探测（Emby/Jellyfin 双兼容）；:8097 反代默认升级 auto 并新增 bypass_intranet/bypass_cidrs 与 WebSocket 转发；/dl2/、:8097 与 /dav/ 统一 302 no-store 与 3 层片头缓存',
      '按云盘账号自定义整理冗余目录 + CAS 404 自愈：支持分账号定制冗余根并四方联动防误伤；CAS 播放遇 404 触发 single-flight 按需重新秒传自愈；三波次开机编排让 Web/播放 1 秒就绪，同步/追剧双向防孤儿关联并清理 7 份前端孤立组件',
    ],
  },
  {
    version: 'v2.59.0',
    tag: '追剧/电影高画质延迟等待窗口 · 四道护栏自动洗版升级 · TG Bot「⚡ 立刻转存」',
    title: '追剧 / 电影高画质延迟等待窗口 + 四道安全护栏自动洗版升级（Cutoff）+ 10 盘先落地校验再安全回收 + 全栈 UI / 通知 / TG Bot「⚡ 立刻转存」闭环（OpenAPI 509 路由 · 吞错 0/0）',
    highlights: [
      '支持全局/分档/单任务三层画质策略与当日截止时刻等待窗口，同批次多分辨率择优去重；自动洗版配备封顶、冷却、近期入库窗与防假 4K 四道护栏，先落地校验再安全回收旧版',
      '设置页新增「画质等待与洗版」面板，任务卡/预演弹窗展示等待与洗版胶囊，任务详情与 TG 通知附带「⚡ 立刻转存」按钮即时突破等待窗',
    ],
  },
  {
    version: 'v2.58.3',
    tag: '官方交流群 @cloudautostrm 接入 · 重启就绪通知 · NFO 补全自动局部刷 Emby',
    title: '网站与 TG 机器人接入交流群 @cloudautostrm + 重启启动通知 + NFO 补全后自动通知 Emby 局部刷新 + AI Top-3 别名核验与 SQLite 短会话隔离（OpenAPI 507 路由 · 吞错 0/0）',
    highlights: [
      'Web 顶栏/登录页与 TG Bot 启动通知//start/menu 统一接入官方交流群 @cloudautostrm；NFO 补全后按 100 目录分批局部刷新 Emby，绝不触发全库重扫',
      'AI 别名核验扩至 Top-3 解决总集篇占位漏检，tmdb_cache/identify_cache 全面切短会话消除 SQLite 同线程写锁自死锁',
    ],
  },
  {
    version: 'v2.57.5',
    tag: '多网盘新增首扫“伪绿”根治 · 夸克防崩/循环游标熔断 · 115 OpenAPI 限页与 CST 时间戳对齐',
    title: '多网盘新增首扫“伪绿”根治 + 审计 R1 F-M01–F-M04 全量闭环：夸克 data: null 防崩、阿里/迅雷/139 循环游标即时熔断、115 OpenAPI 限页对称与无时区 CST 时间戳对齐（零新迁移 · OpenAPI 503 路由 · 吞错 0/0）',
    highlights: [
      '多网盘新增首扫“伪绿”根治：run_strm_sync 显式捕获后台扫盘锁忙并纳入 refresh_errors 与 skipped_os_errors；前端完整性横幅综合判定 syncIntegrityIncomplete，彻底杜绝仅看 failed_dirs === 0 误亮绿灯',
      '全网盘翻页与时间戳审计 R1 收口：QuarkAdapter 兼容 data: null 防 TypeError；阿里/迅雷/139 遇循环游标或零新增页即时熔断；115 OpenAPI 对齐限页推进 offset；拒收 0/-1 远端时间戳并按 UTC+8 对齐 115 无时区时间',
    ],
  },
  {
    version: 'v2.57.4',
    tag: '123 大目录 >500 项翻页截断根治 · 外部 /strm 防误删 · 文件管理按名称/时间排序',
    title: '123 云盘 >500 项大目录翻页截断根治与全网盘翻页加固 + 外部 /strm 防误删 STAGING-B1/B2 + 新建网盘保存前实时选目录 + 文件管理按名称/更新时间排序（零新迁移 · OpenAPI 503 路由 · 吞错 0/0）',
    highlights: [
      '123 云盘大目录不再截断：Web/OpenAPI 对齐 OpenList 协议（limit=100 + Page 递增 + 10 万项上限），根治 >500 项大目录第 1 页截断；文件管理新增按名称/更新时间升降序切换并保留真实 updated_at',
      '外部 /strm 防误删 STAGING-B1/B2 + 保存前实时选目录：0 扫描路径与首次无有效 manifest 强制禁删；已有清单后仅放行本系统 /dl2/ 归属文件；新增 /api/drive-accounts/preview-browse 支持新建/编辑保存前即刻选目录',
    ],
  },
  {
    version: 'v2.57.3',
    tag: '跨平台迁移 5–10x 异步预演 · STRM 首屏 3 选 1 & 防误删 · 123 原生移动 · 新建账号保存前选目录',
    title: '跨平台迁移单趟高速异步预演 + STRM 首屏 3 选 1/秒开内建/外部 /strm 两层防误删 + 123 网盘原生移动与蓝光封装分离 + 7 项深度打磨（保存前实时选目录/综艺 tmdb_season/追剧秒开/手动整理改季集）+ MySQL 8.0 4-Job CI（OpenAPI 503 路由 · 吞错 0/0）',
    highlights: [
      '跨平台只读导入 5x–10x 提速与异步预演：单趟 os.scandir 快照 + 4 条异步预演进度/续传/取消接口；放行季父目录与 9 类附属子目录、支持 0/1/2 级剥离对齐并修复 /strm/115 等子目录目标 TMDB 自动补全',
      'STRM 首屏 3 选 1 + 秒开内建 + 外部 /strm 两层防误删：合并生成模式与目录结构，默认内建开启防伪文件 ID 锚点并移除冗余总开关；首次无清单强制禁删且仅放行本系统 /dl2/ 归属文件，彻底保护外部挂载 .strm；修复双进程冷启 secrets.json 锁竞态',
      '123 原生移动、蓝光多版本分离与 7 项深度打磨：Pan123 补齐 move_files() 全通道；新增 .mkv/.mp4 蓝光封装电影多版本分离；新建/编辑网盘支持保存前实时「选目录」与路径防呆；修复综艺 tmdb_season 正片误判、追剧列表秒开、手动整理采纳/改季集、平板/手机端卡片排版及 4-Job CI（含 MySQL 8.0 索引去重迁移）',
    ],
  },
  {
    version: 'v2.57.2',
    tag: '上线前深度审计 P0/P1/P2 全闭环 · MySQL 双库免疫 · 30–50 并发 302 收敛 · 全站 RBAC/防丢收口',
    title: 'v2.57.0 全站上线前深度审计 P0 + P1 + P2 全量整改闭环：安全边界/SSRF/代理隔离、MySQL 双库免疫、30–50 并发 302 与双进程收敛、Edge Protocol v1.1 防 DoS、PB 级 STRM 原子写盘与全量前缀审计及前端全站 RBAC/防丢/轮询/无障碍收口（OpenAPI 498 路由 · 吞错 0/0）',
    highlights: [
      'P0 安全边界与代理纵深加固：/api/dl2/edge/resolve、:8097 反代与流式反代全面收紧鉴权、HMAC 与逐跳 SSRF 校验；新增 validate_account_proxy_url() 全链路拦截回环/云元数据并补齐 socks* 脱敏；本地路径边界与备份回滚 Fail-Closed',
      'P1 MySQL 免疫、30–50 并发 302 与 PB 级 STRM 原子写盘：lsdir_cache 升级 NFKD+casefold 路径键；热命中 0-DB 策略缓存、SingleFlight 超时 504 收敛、Edge v1.1 防 DoS 与 DB 解耦；STRM 改用短随机临时名 .strmtmp.<hex12> 彻底免疫 Linux 255B 报错',
      'P2 全站 RBAC、30–50 账号防丢与轮询卫生：权限空态 Fail-Closed 与 15+ 按钮权限对齐；DriveAccountSheet/302/TMDB/整理表单防覆盖丢草稿；全站轮询补齐 AbortController/inFlight 互斥与 Escape 无障碍关闭',
    ],
  },
  {
    version: 'v2.57.1',
    tag: 'STRM 主卡合并伴随字幕/NFO/海报 · 115 外部删源说明 · 全局调度总闸全覆盖',
    title: 'STRM 同步主卡合并伴随字幕/NFO/海报补全（唯一开关持久化 + 全量补漏/增量仅补变动目录）+ 115 外部实时删源说明 + 全局调度总闸全覆盖（OpenAPI 498 路由 · 吞错 0/0）',
    highlights: [
      '撤掉下方独立伴随磁贴，主卡常驻一行简洁开关并持久化唯一偏好至 backup_restore；全量同步自动全库伴随补漏，增量/入库仅补变动目录；工具箱精简为 3 格均衡布局',
      'task_scheduler 统一接入 _skip_if_scheduler_paused() 覆盖全部后台定时任务（不影响 302 播放与手动执行），并移除空转配额数字框',
    ],
  },
  {
    version: 'v2.57.0',
    tag: '全站深度体检 3 批次收口 · 去套娃导航 · 30–50 账号防护 · 20 处原生弹窗清零',
    title: '全站深度体检与 3 批次打磨收口：TG 探活/分享预览/调度日历 3 项线上缺陷根治 + 播放日志白屏与 4 处断链修复 + 去套娃导航/30–50 账号自适应 + 全站 20 处原生 confirm/prompt 清零（OpenAPI 498 路由 · 吞错 0/0）',
    highlights: [
      '修复 TG 个人号探活 UnboundLocalError、分享预览跨会话泄漏、调度日历 50 处同分钟冲突与前缀审计 8 秒封顶；修复播放日志白屏与 4 处页面断链',
      'OperationLogsPage 等去除嵌套二级 Tab、TasksPage 115 离线与订阅求片置顶、全局 <select> 垂直居中修复、30–50 账号下拉/限高自适应及全站文案大白话脱敏',
    ],
  },
  {
    version: 'v2.51.0',
    tag: '可视化自定义洗版（upgrade） · 一键 302 链路探针 · 外部边缘网关协议 v1 · 115/百度极速扫盘进度修复',
    title: '开源体验深度打磨 5 批次 + 外部边缘播放网关协议 External Edge Protocol v1 + 115/百度极速扫盘进度与 STRM 动线重排 + 可视化自定义洗版规则与智能洗版（upgrade）（新增 1 迁移 · OpenAPI 473 路由 · 吞错 0/0）',
    highlights: [
      '可视化自定义洗版规则 & 智能洗版（upgrade）+ 外部边缘网关协议 v1：支持清晰度/片源/DV/HDR/Atmos/中字/压制组/体积区间与枪版淘汰自定义评分（含 3 套预设），高优自动将旧版移入 /冗余/ 且失败自动回滚；新增 edge_gateway_nodes 表与 HMAC-SHA256 边缘网关协议',
      '一键 302 播放链路探针 + CAS 透明灾备 + 115/百度极速扫盘实时进度：支持 .strm//dl2//网盘路径 4 阶段探测与 20s 负缓存；跨盘秒传复用哈希且主盘失败透明切备用源；修复极速扫盘卡 0 假象、115 三态互斥单选、默认目录冲突一键同步及 STRM 主页动线重排',
      '新手 5 步开播引导 + 异步扫盘通知 + 前端 Bug 清零：首页服务端直算 5 步开播引导、探针/自检一键「去修复 →」直达、重写开源 README 与开箱即用 docker-compose.yml；多盘扫盘/通知彻底异步化，新增 404 页与全站毛玻璃确认弹窗',
    ],
  },
  {
    version: 'v2.50.1',
    tag: '移动端丝滑度全面升级 · 四大管理页手机卡片流 · 扩展市场 13 套精选插件',
    title: '移动端原生触控与单层流畅滚动（16 页消缝隙 + 38+ 弹窗 dvh + 四大管理页手机卡片流）+ 115 离线联动即时扫描修复 + 扩展市场新增 8 套官方精选插件配方至 13 套（OpenAPI 463 路由 · 吞错 0/0）',
    highlights: [
      '移动端与 PWA 体验全面升级：AppLayout 100dvh + 单层滚动消除 16 页吸顶缝隙；sw.js v2.50.1-r3 对静态产物启用 Cache-First 秒开；38+ 弹窗统一 dvh 防键盘遮挡；文件管理、自动订阅（5 分表）、跨盘同步与运维日志新增 < md 手机端大触控卡片流；修复 115 离线目录监控漏检（offline_complete 绕过 life_event）',
      '扩展市场官方精选扩容至 13 套（全覆盖 6 大业务分类）：新增 Emby/Jellyfin 每日入库日报、ChineseSubFinder/Bazarr 字幕触发、Kodi 局部扫库、钉钉/飞书加签卡片、Gotify/Ntfy 推送、Home Assistant 播报、Notion 影视数据库直写与青龙面板批量任务触发，全部通过 5 层 AST 安全审计',
    ],
  },
  {
    version: 'v2.50.0',
    tag: '14 项安全/正确性 Blocker 清零 · 统一云盘变更与入库编排中枢 · 防和谐脱壳重命名',
    title: '全局深度审计 14 Blocker + 22 Major 清零 + 统一云盘变更/入库编排/探测熔断三大中枢 + 12 项人性化体验升级 + 防和谐混淆命名与追剧脱壳重命名（OpenAPI 463 路由 · 吞错 0/0）',
    highlights: [
      '14 项安全与正确性 Blocker 全清零：/dl2/ 锚点强制 HMAC-SHA256 防 IDOR 与缓存隔离；115/123/阿里 OpenAPI 彻底隔离 Cookie 与跨进程令牌锁；Emby strm_path_map 精确防双前缀与禁删根；伴随镜像 5 跳 SSRF 校验；mtime_prune 收紧为仅叶子剪枝；TG 个人号单连锁与隐私护栏；SQL LIKE 转义与 115 生活事件 180s 延迟窗口/Fail-Closed',
      '后端三大统一调度与防和谐追剧升级：cache_freshness_coordinator 统一 6 大变更源、PostIngestPipeline 6 阶段确定性 DAG（STRM→Sidecar→NFO→Emby→CAS→Prewarm）、BackgroundJobManager 压缩模块级线程池至 5 个、OutboundProbeCoordinator 统一熔断冷却；新增防和谐插符/拆字还原、MMDD期综艺期号与追剧单壳自动脱壳重命名',
    ],
  },
  {
    version: 'v2.49.1',
    tag: 'STRM 方案 A 单页工作台 · 2 Blocker + 5 Major 清零 · 7 项交互升级',
    title: 'STRM「同步与巡检」方案 A 单页三层工作台 + 115 扁平二次扫祖先回填与 flat 跨盘防误删 + 7 项人性化交互升级（OpenAPI 461 路由 · 吞错 0/0）',
    highlights: [
      'STRM 同步页取消二级胶囊分栏改为同页三层平铺（顶部主操作、中间双列巡检/回收、底部折叠懒加载），并修复 flat 跨盘删盘、115 扁平祖先回填、空目录秒返缓存及浏览短会话释放 DB 锁',
      'Cloud115DirPickerDialog 升级缓存秒开 + 搜索过滤 + 原地新建子文件夹；DriveAccountSheet 独立拆出「115 生活事件与极速建库（无需开放平台，Cookie 即可用）」',
    ],
  },
  {
    version: 'v2.49.0',
    tag: '115 扁平极速建库 + O(1) 增量直写 STRM + 实时守护 · 10 盘浏览重构',
    title: '115 扁平全量极速建库 + 生活事件增量 O(1) 直写 .strm + 可选实时守护器 + 10 大网盘分盘目录浏览架构与风控阈值全面重构（OpenAPI 461 路由 · 吞错 0/0）',
    highlights: [
      '新增 115 show_dir=0&cur=0 扁平极速建库、生活事件 O(Δ) 原地写删 .strm 与 15–120s 轻量实时守护器；重构 10 大网盘分盘浏览架构消除全表慢查询，十万级媒体库翻目录从秒级降至毫秒级',
    ],
  },
  {
    version: 'v2.45.8',
    tag: '全局安全稳定性深度审计闭环 · STRM 输出子目录 · 核心引擎拆薄 · 新手 6 项打磨',
    title: '全局深度审计 Batch P0/P1/P2 全闭环 + 三大核心引擎模块化拆薄 + 账号级 STRM 输出子目录 + 新手开播与 UX 6 项打磨（OpenAPI 454 路由 · 吞错 0/0）',
    highlights: [
      '安全、MySQL 8.0 与十大网盘全闭环：堵住 dl2_url_token/SSRF/跨源密钥继承/路径边界防误删漏洞；MySQL 8.0 READ COMMITTED + 跨进程锁 + 拆除 /dl2/ 与 /dav/ 嵌套连接池；加固天翼/百度/123/115/夸克/移动/光鸭边界并统一对齐 8097 反代与 Nginx keepalive 32',
      '新能力与核心拆薄：10 盘新增可选「STRM 输出子目录（strm_output_subdir）」隔离多盘本地目录；拆薄 dl302_strm / dl2_redirect / library_repair 三大核心服务模块，全仓 5 项架构门禁全 0、全量隔离 pytest 全绿',
      '新手与体验 6 项打磨：首页新增「4 步开播引导卡」、整理任务 3 套一键预设 + 实时目录树预览、网盘进阶选项折叠 + 白话副标、表单脏态防误关确认、用户手册补齐「3 分钟开播指南」及 SettingsPage 懒加载',
    ],
  },
  {
    version: 'v2.45.7',
    tag: '静态大库父目录轻探针 · PB 级后台全量前缀审计 · 静默吞错清零 0/0',
    title: '静态大库父目录 mtime 低频轻探针 + PB 级后台异步全量不抽样 STRM 前缀审计 + 全仓历史静默吞错彻底清零（OpenAPI 454 路由 · 吞错 0/0）',
    highlights: [
      '新增 static_library_probe.py（默认关闭、支持热重载）：单层 ls_dir 0 递归探测一级目录变化，与写锁互斥避让，命中变更才派发防抖增量补刷',
      '基于 background_job_manager 新增全量不抽样 STRM 前缀审计后台作业，0 DB 长连接、O(1) 内存可随时取消；清理全仓最后 49 处静默 except，swallow_baseline 永久锁死 0/0',
    ],
  },
  {
    version: 'v2.45.6',
    tag: 'PB 级 MySQL 连接池雪崩止血 · 智能缓存新鲜度协调器 · 200 万分片断点 · AI 液态玻璃胶囊',
    title: 'PB 级大库 MySQL 连接池雪崩全链路止血 + 智能缓存新鲜度协调器全量接线 + 200 万分片防 OOM + Python 3.13 自检清零 + AI 悬浮胶囊重塑（OpenAPI 449 路由 · 吞错 49/54）',
    highlights: [
      '连接池与抗雪崩：/strm/preview 与 /strm/prefix-audit 改短会话 + 逐层预览 + 信号量/Single-Flight/TTL 缓存；drive_account_lsdir_scan 严格拆分 DB 异常与网盘风控（QueuePool Timeout 绝不降速熔断）；拆除 http.ts 超时指数重试',
      'PB 级异步扫盘与游标防 OOM：lsdir-cache/refresh 默认后台异步返回 job_id；200 片分片落盘最高支持 200 万目录；dl302_strm 主键游标分页 5,000 行流式对账；MySQL 连接池开启 LIFO 并调优至 20+30',
      '智能缓存新鲜度协调器与体验：新增 cache_freshness_coordinator.py 全面接入 10 个业务模块与 4 个选目录弹窗（目录选择器超 45s 自动单层快刷、/dl2/ 缺缓存单层急诊自愈）；修复 static.f823 并重塑 FloatingAgentMascot 为极简液态玻璃胶囊',
    ],
  },
  {
    version: 'v2.45.5',
    tag: '网盘目录 5→2 自动动静分离推导 · 10 盘路径全齐 · 监控弹窗可视化选目录',
    title: '网盘账号目录配置大减法（5 框→2 框自动推导）+ 10 大网盘路径入口全齐 + 监控整理弹窗可视化选目录（吞错基线 50/54）',
    highlights: [
      'DriveAccountSheet 将下方 3 个高级路径收纳折叠，留空自动沿用上方默认业务目录动静分离推导并实时预览；123/阿里/百度/迅雷补齐扫盘与 STRM 路径入口，list_supported_dl302_drivers 纳入 123pan 与 aliyun',
      'OrganizeTasksSection 新建/编辑监控与整理任务弹窗增加居中毛玻璃目录树选择按钮，支持云盘零风控浏览与容器内本地目录双端浏览',
    ],
  },
  {
    version: 'v2.45.4',
    tag: '全站弹窗与抽屉统一升级「居中毛玻璃大圆角」设计',
    title: '底层 .modal-surface 升级 + 全站 9 处业务右侧抽屉统一改为居中宽弹窗 + 修复 5 处漏包 Teleport 并统一 17 处高频独立弹窗（零新迁移）',
    highlights: [
      'globals.css 升级 .modal-surface 为 rounded-[24px] sm:rounded-[28px] 明暗双色毛玻璃高光大圆角卡片；AlertDialogContent 与 MonitorModal 统一切换为轻模糊遮罩与大圆角样式',
      'FileManagerPage（冗余区/整理历史）、CreateTaskSheet、CreateSyncSheet、DriveAccountsSection、PluginsSection、OperationLogsPage、MediaRefreshLogsDrawer、OrganizeRunDrawer、IdentifyOverrideDrawer 等 9 处业务右侧抽屉统一改为居中宽弹窗（业务侧滑抽屉清零）',
      '修复 5 处漏包 <Teleport to="body"> 导致的顶栏截断，并统一 17 处高频独立弹窗圆角、遮罩模糊与 z-index 层级（保留 AI 悬浮助手、移动端导航与命令面板原交互）',
    ],
  },
  {
    version: 'v2.45.3',
    tag: '后端并发与停机加固 · 清零 core->services 反向依赖 · telegram_bot 拆薄 · 文件管理全宽',
    title: '剩余 6 处云盘写入口接入写协调锁 + 优雅停机与线程池懒重建 + telegram_bot/handlers.py 拆薄（4036→447行）+ 文件管理全宽收敛（零新迁移 · 吞错基线 52/54）',
    highlights: [
      'drive_trash/library_delete/renumber/library_migrate/sync_executor/native_cas 全面接入分阶段短写锁；dl2_reverse_proxy 与 5 个常驻线程池挂入 main.py 优雅停机；彻底清零 core -> services 反向依赖并锁死 NO_CORE_IMPORT_SERVICE=0',
      '全仓第 1 大文件 telegram_bot/handlers.py 拆薄为 447 行核心 + 6 Mixin + 41 辅助函数；FileManagerPage 释放全宽浏览空间并收敛冗余抽屉；Dl302WebDavPanel 弹窗升级 Teleport z-[90] 并屏蔽根内部备份目录',
    ],
  },
  {
    version: 'v2.45.2',
    tag: 'MySQL 8.0 迁移与一键迁库脚本热修复',
    title: 'migrate-to-mysql.sh 去除旧 Go /app/dl302 报错 + 20260904/20260905 方言引用与自引用 DISTINCT 物化（零新迁移）',
    highlights: [
      'migrate-to-mysql.sh 收敛为 alembic upgrade head + migrate_sqlite_to_mysql.py，移除旧 Go dl302 强校验；20260904/20260905 迁移统一使用 dialect.identifier_preparer.quote 并为自引用外键启用 SELECT DISTINCT 物化',
    ],
  },
  {
    version: 'v2.45.1',
    tag: '内置 :8097 Emby 302 反代外网改写 · Lucky 真实 IP · 外网播放三大方案手册',
    title: '内置 :8097 Emby/Jellyfin 302 反代 PlaybackInfo 外网改写 + strm_path_map + Lucky 真实 IP 识别 + 站内外网播放保姆级教程（零新迁移）',
    highlights: [
      '新增外网 Items/{id}/PlaybackInfo JSON 改写与 strm_path_map 路径映射，保持内网 .strm 一字不改即可外网 Emby 302 秒播并自动脱敏内网 IP/Token；从右向左解析 XFF 识别 Lucky 真实外网 IP',
      'DocsPage.vue 新增「外网播放三大方案保姆级教程」（内置只读 WebDAV /dav/、:8097 Emby 反代、纯 .strm 公网前缀）与 CAS 自动化参数说明',
    ],
  },
  {
    version: 'v2.45.0',
    tag: 'CAS 自动化增量任务 · 内置只读 WebDAV /dav/ · 全站左侧轻竖栏收官',
    title: 'CAS 自动化增量任务（4 道防风控护栏）+ 内置只读 WebDAV /dav/（8 大客户端兼容 + 子账号与 FRP 保护）+ 全站 SubRail 收官（OpenAPI 448 路由）',
    highlights: [
      'CAS 自动化支持入库 60s 防抖增量与夜间低峰定时补漏，内置纯零流量缓存模式/预算上限/低峰时间窗/写锁避让 4 道防风控护栏',
      '内置只读 WebDAV（/dav/）映射 StrmRootDir 隐藏 .strm 后缀并零 API 扫库，全面兼容 Infuse/VidHub/SenPlayer 等 8 客户端，支持多子账号权限与 FRP 带宽保护',
    ],
  },
  {
    version: 'v2.44.3',
    tag: 'SettingsSubRail 选中边框卡片 · 顶部分隔线与全高竖线 · 拓宽左栏 216px',
    title: '补齐 SettingsSubRail 选中边框卡片、顶部分隔线与全高右侧分隔线，并清理识别与命名中心多余跳转（零新迁移）',
    highlights: [
      '选中项补齐 1px 边框与柔底卡片 + 贴边 3px 香槟金指示条；补齐顶部横向分隔线并将两栏改为 items-stretch 使竖向分隔线贯通工作舱全高',
      '桌面左栏由 196px 拓宽至 216px 消除文字省略截断，并移除 TransferAndRenameSection 底部历史遗留旧快捷链接',
    ],
  },
  {
    version: 'v2.44.2',
    tag: '系统设置 7 分区升级「左侧轻竖栏 SettingsSubRail」三级导航',
    title: '新增通用三级子导航组件 SettingsSubRail.vue，系统设置 7 大分区全面接入（零新迁移）',
    highlights: [
      '桌面宽屏（lg+）：PageFrame 内部左侧提供 196px 无底色轻竖栏（1px 右分隔线 + 暖金 2.5px 选中竖条 + 标题与短说明 + 状态点），与顶部实心胶囊二级 Tab 拉开视觉层级',
      '平板与手机端自动退化为单行横向可滑动底线 Tab，完整适配浅色与深色主题（MediaLibrary/Dl302/TransferAndRename/NotifyAndChannels/SearchAndAiEngines/Plugins/SystemMaintenance 全接入）',
    ],
  },
  {
    version: 'v2.44.1',
    tag: '登录页 PageFrame 样式提升 · 海报磨砂卡片热修 · 恢复页眉副标题',
    title: '修复 /login 登录卡丢圆角与边框（Vite 异步分包 CSS 漏载热修）+ 海报磨砂玻璃样式 + 恢复系统设置页眉副标题（零新迁移）',
    highlights: [
      '将 PageFrame .page-workspace-frame* 与 .page-pane-* 样式提升至全局 globals.css，确保 /login、/setup 等懒加载入口首屏即命中 24px 圆角与顶部镜面高光线',
      'LoginPage.vue 切换 <PageFrame padding="none"> 并新增海报背景磨砂卡 .login-card--backdrop（深曜石/清透雪白 + blur(28px)）',
    ],
  },
  {
    version: 'v2.44.0',
    tag: '缓存并发一致性 · 302 默认全开与随机 Token · 一键更新存量 STRM · 全站 PageFrame 收官',
    title: '文件管理缓存并发一致性专项 + 302 默认全开与新装防盗链 Token + 一键后台更新存量 STRM + 全站 PageFrame 补齐（零新迁移）',
    highlights: [
      '写代际防 ABA 脏覆写 + 定向刷新等写锁（15s）+ 文件管理 mkdir/rename/delete 互斥写锁与 Write-Through 写穿缓存 + 前台占锁提示横幅自动探活刷新',
      'file_manager 分区差异化软 TTL（hot 120s / cold 1800s / 默认 600s）与顶部「实时浏览」开关；手动整理云盘文件夹有界实时展开（最多 12 次 ls_dir 并回写缓存）',
      '302 默认启用全部 8 大网盘，全新安装自动生成 24 位随机 Dl2UrlToken，变更后弹窗一键后台更新存量 STRM；补齐剩余 7 个运维页接入 PageFrame',
    ],
  },
  {
    version: 'v2.43.4',
    tag: '全站 PageFrame 主工作舱边框柔光 · 暗黑模式全仓根治',
    title: '全站统一「纯净纸面主工作舱」边框与 3 项克制视觉特效 + 暗黑模式 :global(.dark) 编译失效全仓根治（零新迁移）',
    highlights: [
      '新增 PageFrame.vue 统一覆盖 12 个核心功能页（顶部 1px 镜面折射丝线 + 指针漫游 1.5px 暖金柔光跟随 + 分区微浮入场）',
      '定位并根治 Vue <style scoped> + Tailwind v4 裁切 :global(.dark) 的问题，将 AgentFloatingDrawer/ManualOrganizeDrawer/HomePage 暗色规则迁入非 scoped html.dark 块',
    ],
  },
  {
    version: 'v2.43.3',
    tag: '清透雪白悬浮 · AI 跨页悬浮气泡岛 · 运维/设置职责理顺',
    title: '手动整理清透雪白悬浮 + AI 智能体右下角独立悬浮气泡岛（跨页常驻/拖拽/宽屏切换）+ 系统设置与运维中心职责理顺（零新迁移）',
    highlights: [
      'ManualOrganizeDrawer 落地高明度清透雪白悬浮面板并优化 3 项核心勾选提示；AgentFloatingDrawer 升级为指针不遮挡的右下角独立悬浮气泡岛，支持跨页保留对话、自由拖拽与 440/720 宽屏切换',
      '系统设置第 8 分区更名为「网络与外观」，探针与诊断/维护与备份统一迁入「运维与日志」Tab 4/5，全链路旧书签自动平滑重定向',
    ],
  },
  {
    version: 'v2.43.2',
    tag: '吞错基线压降至 54 · 私有符号公开化 · 实时写协调锁前端可视化',
    title: '后端轻量收口与 2 项审计 Minor 闭环 + 吞错基线永久下锁至 54 + 实时写协调锁（active_writes）前端可视化（零新迁移）',
    highlights: [
      '全仓剩余 8 个跨模块私有符号公开化（保留兼容别名）+ 12 个单键 SystemConfig 模块收敛至 system_config_store + 清理 36 处静默 except，swallow_baseline 下锁至 54/54',
      '闭环 auto_unarchive move_files -> delete -> rename 顺序与诊断包 Bearer/Basic 脱敏及 _BUNDLE_LOCK 409 防并发；HomePage 与诊断页实时展示写协调锁占锁明细',
    ],
  },
  {
    version: 'v2.43.1',
    tag: '吞错基线压降至 90 · 审计 2 Blocker 闭环 · 两大 3400+ 行组件拆薄',
    title: '静默吞错下锁至 90 + 跨模块私有函数公开化 + 写锁观测 + 审计 2 Blocker/1 Major 加固 + CreateTaskSheet/Dl302Section 拆薄（零新迁移）',
    highlights: [
      '清理头部 6 文件 66 处静默 except（baseline=90）；6 组 17 个跨模块符号公开化；5 模块迁入 system_config_store；overview/diagnostics 接入 active_writes 观测',
      '修复 mediainfo_sync 读写回归并加固 auto_unarchive（ls_dir 非空校验/退避上限/返回码校验）与 diagnostics 流式打包防双写；CreateTaskSheet/Dl302Section 由 3,400+ 行拆薄至 ~200 行',
    ],
  },
  {
    version: 'v2.43.0',
    tag: 'TMDB 全季匹配 · 追剧自动云解压 · 一键脱敏诊断包 · 手动整理毛玻璃重构',
    title: 'TMDB 全季与特别篇绝对集号智能匹配 + 追剧压缩包识别与原生自动云解压 + 诊断模式与一键脱敏诊断包 + 手动整理毛玻璃悬浮重构（零新迁移 · OpenAPI 442 路由）',
    highlights: [
      'TMDB 全季与特别篇智能匹配（tmdb_season）：自动索引全部季与 Season 0 剧集列表，多信号打分（0–1.0，近分差标 needs_confirm 防误配），统一并入手动整理与库内重整',
      '追剧原生自动云解压（zip/rar/7z）：CreateTaskSheet 独立「自动解压」配置卡，放行根目录与子目录压缩包，原生阶段幂等云解压（支持夸克/UC SVIP，其他盘显式 WARN 保留原包），单视频产物自动重命名并触发定向刷新与 .strm 生成',
      '诊断模式与一键脱敏诊断包：新增 /api/diagnostics/* 4 接口与设置页入口，持久化 DEBUG 镜像采集（16 MB × 4，终端保持 INFO 防刷屏）并一键导出脱敏诊断 ZIP；手动整理重构为悬浮居中毛玻璃面板并修复 cloud:<id> 选目录报错，设置页顶栏与 STRM/TMDB 细节全面收敛',
    ],
  },
  {
    version: 'v2.42.1',
    tag: '线上审计紧急热更 · 清零 1 Blocker + 4 Major + 3 Minor',
    title: '阿里云/迅雷 OAuth 前置刷新锁自死锁根治 + MonitorFileRecord 已入库保留回流 + 空目录/NFO/AI 传图落盘闭环（OpenAPI 438 路由）',
    highlights: [
      'Blocker-1：线程局部持锁集合消除刷新锁自死锁，锁超时终止并发重复刷新；Major-1/2/3：保留 applied 台账并支持回流重置、保护嵌套授权根不误删、阻断 account 布局 NFO 跨账号串写',
      'Major-4 & Minor：AI 助手多模态图片改为受控落盘 + 轻量引用（根治 MySQL 64KB TEXT 爆列，含鉴权读取与定期清理）；全局捕获 AccountWriteBusyError 返回 409',
    ],
  },
  {
    version: 'v2.42.0',
    tag: '后端四大架构加固支柱 · Agent 抽屉防重叠 · 多套自定义命名模板',
    title: '后端四大架构加固支柱 + Agent 快捷抽屉防重叠 + 输出命名风格多套自定义模板/重命名/一键还原默认（Alembic Head 20260914_strm_scrape_source_fid）',
    highlights: [
      '支柱一/二（并发与路径）：新增 account_write_coordinator.py 可重入写协调器、OAuth 刷新锁前置与定向扫描排队；本地监控源 NFO 直落视频同级目录、Emby 刷库传递旧/新双路径，并联动搬移伴随字幕与清理空目录',
      '支柱三/四（心跳与一致性）：全链路接通 task_heartbeat 与动态续期、库内重整作业持久化恢复与优雅停机；新增 strm_scrape_items.source_fid（防改名丢 locked/tmdb_id）、删账号/任务级联清孤儿与消失文件驱逐，吞错基线收紧至 159',
      '前端体验：Agent 快捷抽屉与悬浮机器人感知业务弹窗避让防重叠；「输出命名风格」支持添加/切换/重命名/删除多套自定义模板并一键还原内置默认（37 passed + 5 门禁全绿）',
    ],
  },
  {
    version: 'v2.41.7',
    tag: '彻底移除工作流编排前后端全栈 · 幂等迁移清表 · 吞错基线收紧至 160',
    title: '彻底移除工作流编排前后端全栈 + Alembic 幂等迁移清理 4 张表 + 吞错基线收紧至 160（OpenAPI 437 路由）',
    highlights: [
      '删除 workflows 全栈路由/模型/引擎/锁及全仓 12 处旁路引用（包含 2 个冗余 AI 工具），静默吞错基线由 174 永久收紧至 160（减少 14 处）',
      '新增单一 Alembic head 20260913_drop_workflows_tables（幂等清理 workflows/workflow_runs/workflow_run_steps/workflow_task_locks 4 张表并支持完整 downgrade）',
      '更新 OnboardingTour.vue 新手引导与 OpenAPI 类型 api.gen.ts（437 paths）',
    ],
  },
  {
    version: 'v2.41.6',
    tag: '「监控与整理目录」迁入顶栏「整理」·「分类规则」置入系统设置首位',
    title: '下线工作流编排前端入口 + 新增 OrganizeDirectoriesPage（/organize/directories）+ 系统设置首位升级为「分类规则」（零新迁移）',
    highlights: [
      '下线 WorkflowsPage.vue 并保持 3/3/3/3 导航对称，/workflows 自动重定向至 /organize/directories；原系统设置「目录与监控」迁入顶栏「整理 → 监控与整理目录」',
      'SettingsPage 首位直接展示「分类规则」（section=category_rules），旧书签 /settings?section=monitor_tasks 自动分流跳转',
    ],
  },
  {
    version: 'v2.41.5',
    tag: 'STRM 必选总开关引导 · 追剧左下角执行日志 · 综艺进度条 · 单一命名入口',
    title: 'STRM 必选总开关跨页联动提醒 + 追剧卡片左下角执行日志弹窗 + 综艺槽位/日期人性化展示 + 追剧命名入口合并（零新迁移）',
    highlights: [
      'Dl302Section「STRM 开关与配置」新增未开启横幅与「一键开启 STRM」，DriveAccounts/MonitorTasks 同步增加跨页提醒；CreateTaskSheet 收敛为唯一「命名方式」主下拉框',
      '新增 GET /api/tasks/{task_id}/executions 与 TaskExecutionLogDialog.vue，追剧卡片与列表左下角点击即可查看最近 20 次时间线、逐文件明细与步骤日志；formatEpisode() 人性化展示 MMDDXX/YYYYMMDD 综艺期号',
    ],
  },
  {
    version: 'v2.41.4',
    tag: 'P0 防截断/防误删 · 移动 139 60s 假卡死根治 · 通知日报 · Season 00 反查',
    title: 'P0 稳定性/防误删全闭环 + 移动云盘 60 秒假卡死根治 + 通知全链路与每日订阅日报 + 特别篇 Season 00 反查 TMDB + 19 处前端说明补齐（零新迁移）',
    highlights: [
      'OperationLog.detail_json 改结构化二分裁剪防 500；cloud139_adapter.py 转存前快照目录彻底根治 60s 假卡死；刮削与 TMDB 锁接入短事务/重试消除 database is locked',
      'dl302_strm/applier/organize_records 补齐跨账号/空缓存防误删与支持移动前置校验；接通 sub_added/sub_completed 与每日 21:30 订阅日报；Season 00 三级反查 TMDB 官方剧集表并补齐全站 19 处说明',
    ],
  },
  {
    version: 'v2.41.3',
    tag: 'P0 SQLite 写锁根治 · 账号默认转存/媒体库目录 · AI 多模态看图 · 提取码隔离',
    title: 'P0 监控整理 SQLite 写锁根治 + 网盘账号独立默认转存/媒体库目录 + 追剧提取码隔离与双胶囊路径推荐 + AI 助手多模态上传图片（零新迁移）',
    highlights: [
      'monitor_organize/runner.py 全面切换短事务提交（写锁降至 <5ms），/api/auth/login|refresh 接入 with_db_retry，根治批量整理触发 503 DB_BUSY',
      'DriveAccount 新增 default_transfer_dir 与 default_library_root；追剧弹窗彻底隔离提取码并改「落转存目录 / 直达媒体库」双胶囊推荐；AI 助手支持拖拽/粘贴截图多模态识片',
    ],
  },
  {
    version: 'v2.41.2',
    tag: '手动整理目的路径严格同账号隔离 · 云盘防误填本地路径护栏',
    title: '手动整理目的路径严格同账号隔离 + 云盘防误填本地/宿主机路径双向护栏热更（零新迁移）',
    highlights: [
      'ManualOrganizeDrawer.vue 移除当前云盘未配目标库时回退展示其他云盘目标库的兜底逻辑，严格按当前云盘 account_id/account_name 过滤，杜绝跨账号串台；修复留空显示「自动（原地）」及目录树无效路径自动回落根目录',
      '云盘整理下检测到 /vol*、/mnt、/media/strm、C:\\ 等疑似本地路径时前端立即弹出琥珀色提醒与「改选云盘目录」快捷按钮；后端 organize_records.py 拦截 Windows 盘符（400 VALIDATION_ERROR）并对宿主机路径返回显式 warnings',
    ],
  },
  {
    version: 'v2.41.1',
    tag: 'MP v2 文件夹一键整理与刮削 · 文件管理 2 Tab 与双端回滚 · 综艺重整修复',
    title: 'MP v2 风格文件夹一键整理与手动刮削 + 手动整理可视化选目录/模板与综艺覆写 + 文件管理精简 2 Tab 与云盘/本地双端回滚进度条 + 综艺重整/手机端/审计 4 Minor 闭环（零新迁移）',
    highlights: [
      '文件夹一键整理/刮削 & 文件管理 2 Tab 精简：FileManagerPage 收敛为「目录浏览与整理 | 整理冗余区」2 Tab，放开文件夹行与多选栏一键整理/刮削（新增 ManualScrapeDialog 支持 TMDB 搜片强绑定）；ManualOrganizeDrawer 升级自动+已配置目标库下拉+零风控可视化目录树，支持按次覆写命名模板（全局/标准/MP 多版本/$魔法正则/自定义）与综艺编集；大目录自动顶栏 LongJobProgressBar 实时进度/安全停止，右上角「整理历史/回滚」支持云盘、本地与旧版批次一键回滚（OpenAPI 增至 445 路由）',
      '综艺库内重整与重编号 4 项修复：解除 library_repair 综艺禁改名限制并支持 date_seq / slot / keep_name、修复先导片 S00E131 误配与 /影视/综艺/电视剧/综艺/ 双重套娃、自定义 target_dir 自动补全 Season XX；原生兼容无 SxxExx 原始日期散文件并补齐「还有加更 / 超前彩蛋 / 先导片上/下」识别',
      '手机端适配 & 4 项审计 Minor 闭环：修复通知模板页长标题撑爆手机视口与夜间免打扰布局；收紧 AI 插件 urllib 白名单至仅 urllib.parse；修正缓存 size=0 + 洗码上传体积计算；加强移动 139 Bearer/Basic 与创建报错体脱敏，error_catalog 补齐移动 139 提示与 4 项错误码（24/24 定向回归与 5 道门禁全绿）',
    ],
  },
  {
    version: 'v2.41.0',
    tag: '安全审计 4+6 闭环 · 移动 139 原生流式上传 · 全宽 12 栅格设置',
    title: '安全审计 4 Blocker + 6 Major 全面闭环 + 移动 139 原生流式上传器 + 跨盘同步互通矩阵/OpenList 收拢/防呆 + 顶栏与系统设置全宽 12 栅格分栏合理化（零新迁移）',
    highlights: [
      '4 Blocker + 6 Major 安全与缺陷清零：AI 生插件禁主进程自动执行并收敛为严格 AST 导入白名单；插件市场预览升为 PLUGIN_WRITE + 超管 + SSRF 逐跳阻断 + OOM 体积硬限；media_sync_hooks 修复并发/事务后置；三档删剧与 Emby Webhook 废除宽泛 LIKE/stem 匹配，改多级路径+URL 精确校验与歧义保护；修复全 8 盘头嗅探/AI 看图与 ffmpeg 白名单、真实 trashed_count 与删源防自毁、通知废除 str.format 堵死遍历 DoS',
      '移动 139 原生流式上传器 & 同步矩阵防呆：新增 cloud139_upload.py 对齐 OpenList 139 personal_new 协议（分片规划/Spooled 流式 PUT/403 续签/合并），开放 115/夸克/UC/天翼/光鸭 → 移动 139 免 OpenList 直传（支持删源/.iso/洗码）；SyncPage 新增「互通支持矩阵」白卡与右上角 OpenList 弹窗，CreateSyncSheet 默认网盘↔网盘并实时组合防呆',
      '顶栏精简 & 系统设置 12 栅格分栏：Header 收敛冗余 ⌘K 按钮至「捷径」浮层底部；Dl302Section/ResourceSearch/Tmdb/AiConfig/OutboundProxy/LoginBackground/MagicRegex 升级 1440px 全宽双栏分栏；68/68 定向回归与 5 道门禁全绿，swallow_baseline 下锁至 174',
    ],
  },
  {
    version: 'v2.40.2',
    tag: '修复设置页「进阶引擎（CAS / 反代）」折叠展开位置错位',
    title: '修复设置页「播放与 302 策略 → 进阶引擎（CAS 秒传 / 播放器反代）」展开位置错位导致不可见的 Bug（零新迁移）',
    highlights: [
      'Dl302Section.vue 将 CAS 管理与反代设置面板移至「进阶引擎」折叠栏正下方并限定仅在 dl302 子 Tab 激活时显示，切页签自动收起不串页',
    ],
  },
  {
    version: 'v2.40.1',
    tag: '同步运行结构化摘要条 · 白卡边框与暖金按钮 · 顶栏精简',
    title: '跨盘同步弹窗结构化运行摘要条 + 片名纠正左侧白卡边框 + 首页自定义按钮暖金激活态与层级修复 + 顶栏移除冗余日志图标（零新迁移）',
    highlights: [
      '跨盘同步运行摘要条：SyncLogDialog.vue 与 sync_executor_dl302.py 新增实时/历史耗时、已传体积/总量、平均吞吐（MB/s）、已删源文件数、失败原因 Top 3 归因直筛胶囊及一键复制失败清单',
      '白卡边框与悬浮层级：IdentifyWordsSection.vue 左侧分类栏补齐 glass-panel 圆角白卡边框；HomePage.vue 首页自定义按钮展开态改暖金渐变并提升面板层级至 z-[60] 防悬浮 AI 机器人遮挡；Header.vue 移除与「捷径」重复的独立日志图标',
    ],
  },
  {
    version: 'v2.40.0',
    tag: '四层媒体双向同步 · 扩展市场/AI生插件 · 跨盘删源洗码 · 悬浮AI机器人',
    title: '四层媒体双向同步与 Emby 漂移自愈 + 多账号优先队列/139 提取码回写/TMDB 自动路径 + 卡片化扩展中心与 AI 生成插件 + 跨盘删源/假后缀/洗码与历史报告 + 顶栏捷径与悬浮 AI 小机器人（零新迁移）',
    highlights: [
      '四层媒体双向同步与 Emby 漂移自愈：新增 media_sync_hooks.py 修复 STRM 根目录解析与联动补刷；Emby Webhook 支持仅清本地缓存安全模式与 trash_drive 双模式，并新增 /api/library-admin/emby-drift/reconcile 与漂移对账卡片',
      '追剧升级 & 扩展中心/AI 生插件：修复移动 139 分享提取码回写、TMDB 绑定自动填推荐保存路径、新增多账号优先队列与任务级 AI 兜底；上线卡片化「扩展中心」支持 GitHub 插件源 AST 审计安装及 AI 一句话生成安全插件（OpenAPI 增至 438 路由）',
      '跨盘同步 & MP v2 交互打磨：支持单向安全删源文件、防和谐假后缀（.iso）、强制洗码（+32B）与仅重试失败文件，重构深色日志终端为 #0d1117 风格；新增顶栏 2×4「捷径」浮层与全局可拖拽悬浮 AI 小机器人，设置页升级白卡胶囊与存储目录原地浏览；40/40 回归全绿，静默 except 净降至 174',
    ],
  },
  {
    version: 'v2.39.14',
    tag: '追剧判重 & 发现已入库状态实时核验（根治删剧幽灵跳过）',
    title: '追剧按集判重与发现页「已入库」状态实时核验修复，根治手动在网盘或 Emby 删剧后历史整理台账幽灵跳过（零新迁移）',
    highlights: [
      '交叉核验防幽灵跳过：library_episode_dedup.py 与 build_library_status_index() 在读取 MonitorFileRecord 台账时交叉核对 DriveAccountLsdirCache / 本地文件存在性，剔除已删作品的虚假「已入库」与幽灵跳过；三档删除同步清理 MonitorFileRecord；29/29 回归全绿，swallow 基线净降至 188',
    ],
  },
  {
    version: 'v2.39.13',
    tag: '极简 3/3/3/3 导航 · 顶部 8 Tab 全宽设置 · 追剧批管 & 通知静默',
    title: '极简 3/3/3/3 导航 + 顶部 8 Tab 全宽设置与折叠目录卡 + 整理记录紧凑长条卡 + 追剧批量管理/一键换链 + 发现直搜云盘 + 通知空变动静默与富模板编辑器（零新迁移）',
    highlights: [
      '导航与设置改版：主导航收敛为「首页 + 3/3/3/3」（TG 并入通知）；SettingsPage 改为顶部横排 8 Tab + 搜设置项 + 全宽工作区，「目录与监控」升级存储状态方卡 + 多列可折叠目录卡',
      '效率闭环与通知静默：整理记录升级 74px 双行长条卡；追剧新增批量管理、进度条、失效一键重搜换链与中文规则预设；发现页显示已入库/追更中并支持详情直搜云盘；通知落地 0 变动静默门控与富模板预览编辑；32/32 回归全绿，OpenAPI 432 路由',
    ],
  },
  {
    version: 'v2.39.12',
    tag: '整理记录总账 · 统一文件管理中心 · 三档防复活清理 · 夸克三板块指南',
    title: '整理记录总账 + 统一文件管理中心 + 三档防复活彻底清理 + 极简导航与播放 302 三路归位 + 夸克 3 板块场景优缺点/一键预设（零新迁移）',
    highlights: [
      '整理记录 & 统一文件管理：新增 /api/organize-hub/*（13 路由），提供整理记录总账、统一手动整理抽屉与三档彻底清理（支持自动暂停关联追剧防复活）；「文件管理」中心统一浏览 8 盘+本地目录，零请求读缓存与单层刷新剔除幽灵项',
      '导航归位 & 夸克场景指南：撤销独立「播放与 302」一级侧栏三路就近归位；Dl302Section 补齐夸克 3 板块适用场景与优缺点对比、一键预设及冲突体检；ai_agent/tools.py 按域拆分为 5 模块，OpenAPI 430 路由',
    ],
  },
  {
    version: 'v2.39.11',
    tag: '全站统一识别命名引擎 · 512KB 头探测 & 按需 AI 看图 · 棘轮清零',
    title: '全站统一识别与命名引擎大升级 + 识别与命名中心收口 + 视频头 512KB 嗅探 & 按需 AI 看图识片五重防护 + 后端架构棘轮 12→0 清零（零新迁移）',
    highlights: [
      '全站同源识别命名 & 8 大盲区补强：追剧与整理共享中文季号+数字集号、综艺共享版本词、全站「片名纠正」词表、剧集/动漫 OVA/SP 归 Season 00 与剪辑版共存、>999 绝对集号跨季折算、BDMV 跳过、tvshow.nfo 复用及防和谐谐音目录反推',
      '512KB 探测 & 按需 AI 看图识片：内置 ffmpeg 支持 512KB 视频头探测（零 AI 读内嵌标题/伪装 ISO）及手动触发 AI 看图识片（五重防护 + 独立视觉模型）；设置整合 3 步「识别与命名中心」，后端架构棘轮彻底清零，126/126 回归全绿',
    ],
  },
  {
    version: 'v2.39.10',
    tag: '夸克全场景转码 302 · 5 层识别 & 识别词 · 分享勾选转存 · 监控源一体化',
    title: '夸克全场景转码 302 + 综艺与短集号 3 层识别增强 & 全局可视化自定义识别词 + 分享预览勾选按选转存 + 追剧双视图 + AI 聊天位置记忆与拖拽快跳 + 监控源与整理任务一体化合并（零新迁移）',
    highlights: [
      '夸克全场景转码 302 & 5 层识别增强：dl302_settings 新增 quark_play_mode（all_streaming/wan_streaming/download）、内外网画质（4k/super）及降级策略，tv_streaming 4K 直链稳走 307 避限速；新增 {tmdb-ID} 强锁、GET/PUT /api/monitor-organize/identify-words 5 类全局识别词、行首短集号与多级父目录继承、同目录多数投票与 AI 兄弟样例参考',
      '分享多选转存 & 追剧双视图 & AI 快跳：SharePreviewDialog 支持逐条勾选「仅转存选中 (N)」与「从第 X 集起追」；TasksPage 新增卡片/列表切换；AgentWorkspace 持久化会话与滚动位置并配右侧可拖动实时预览快跳轨道',
      '监控整理一体化 & 验证基线：OrganizeTasksSection 一站式配源与内嵌扫描预览，MonitorOrganizePage 顶栏精简为 3 主 Tab；38/38 pytest、5 道门禁（swallow 净降至 206/218）、OpenAPI 414 路由与 pnpm build 全绿',
    ],
  },
  {
    version: 'v2.39.9',
    tag: '追剧搜源冷却闭环 · 库健康目录净化 · 计划校对与全站说明完善',
    title: '追剧自动搜源策略语义闭环与巡检冷却间隔 + 库健康顶层目录过滤 + 整理看板更名「计划校对」与全站功能定位/使用说明补全 + 站内用户手册同步（零新迁移）',
    highlights: [
      '追剧自动搜源语义闭环 & 库健康目录净化：drama_share_autoupdate.py 落地 when_outdated 进度对比跳过已追平剧集与单任务巡检冷却 min_interval_minutes（默认 3 小时，缺链接/封禁豁免冷却）；library_health.py available_roots 仅保留 / 与含子文件真实顶层目录',
      '全站交互去重 & 命名明确化：追剧同步快照更名「刷新进度快照」，编辑抽屉补全巡检间隔与动态说明；移除整理任务顶部重复按钮；整理看板更名「计划校对」并配 3 步指引（兼容 ?tab=board）',
      '功能定位边界 & 站内手册同步：为计划校对/任务模板/冗余区/识别测试/整理任务/库内重整/NFO 刮削及死链巡检 vs 三方对账补齐一句话清晰定位；DocsPage.vue 同步至 v2.39.9，25/25 回归与 5 道门禁全绿',
    ],
  },
  {
    version: 'v2.39.8',
    tag: '全量审计 4+7 收口 · 自定义规则/追剧同源 · HDR 多版本识别',
    title: '上线前全量审计（4 Major + 7 Minor + 库健康 404）全面收口 + 监控整理自定义规则 & 追剧命名/综艺同源同步 + HDR/SDR/杜比多版本识别 & 手机首页网格重构（零新迁移）',
    highlights: [
      '线上库健康 404 & 4+7 审计收口：库健康扫描默认根改为 / 并返回 available_roots 选择器；dl2 Token 冷启动读库失败 Fail-Closed 返 503；STRM 同步根锁单一互斥消 TOCTOU；库内重整与综艺重编号/后台作业消除伪绿且定向重刮削改为精确文件名 SQL 筛选；AI 工具落库脱敏与 pending 加密、高风险禁 IM 端批准；Nginx 日志移除 $sent_http_location、swallow 基线收紧至 218/218',
      '规则跨模块打通 & 多版本画质引擎：监控整理支持内置/自定义 $XXX 规则与一键 MP 多版本模板；追剧实时同步 $KEY 规则与综艺 slot / 加更 Season 00 策略；新增共享 media_tags.py（DV.HDR/DV/HDR10+/HDR/HLG/SDR/60fps 等）与内置 $AUTO_MEDIA_TAGS / $VARIETY_SLOT，宽容渲染根治单未知占位符回退默认',
      '手机首页网格 & 设置直出：HomePage 手机端状态指标改为 2 列等宽卡片网格；302 设置补齐 dl2_url_token 显隐与 24 位随机生成；13 组 pytest 105/105、5 道静态门禁 0 报错、OpenAPI 413 路由零增删',
    ],
  },
  {
    version: 'v2.39.7',
    tag: '并行预取与反代 4+4 审计 · 豆瓣映画海报恢复 · 手机设置分级',
    title: '增量审计 4 Major + 4 Minor 收口（并行预取零泄漏/防刷链惊群/短读续拉 + 旧 CAS 迁移直达缓存 + 反代 Content-Length/并发锁与探针）+ 豆瓣电影榜海报恢复 + 手机端设置二级分组（零新迁移）',
    highlights: [
      '流式代理与旧 CAS 4 项 Major 加固：dl2_stream_proxy.py _open_segment() 纳入 BaseException 确保取消零泄漏、refresh_attempt_epoch 防惊群误扣冷却；_fetch_window() 补窗内 3 次短读续拉与 Content-Range 校验；native_cas 迁移直传已知缓存区分 not_found 与 download_failed',
      '反代/探针 4 项 Minor 收口：dl2_reverse_proxy 仅在压缩/分块时剥离 Content-Length、RLock + server_obj 状态锁；拦截保留端口 5115/8000；/api/health/probes dl302 按真实监听端口统计；明确 DL2_PROXY_PARALLEL 默认 1（>1 对全反代驱动生效）',
      '影视发现豆瓣恢复 & 手机设置二级分组：douban_client.py 自动回退官方 movie/recommend 与 subject_collection 恢复 20 条高清海报墙（静默 except 净降至 219）；SettingsPage 手机端升级 3 大分组 + 子项横向胶囊；77/77 回归与 5 道门禁全绿',
    ],
  },
  {
    version: 'v2.39.6',
    tag: 'Batch C3+C1 核心拆薄 · 反代 8097/139 CAS 秒传 · 方案 A 归位',
    title: '监控整理 4 阶段拆解 & 追剧路由拆薄 + 反代 gzip/并行预取/移动 139 秒传协议修复 + 系统设置精简与电影卡降噪（零新迁移）',
    highlights: [
      'Batch C3+C1 核心瘦身：runner.py run_task() 拆为 4 阶段（1008→127 行）并抽纯逻辑 planner.py；api/routes/tasks.py 瘦身至 506 行下沉三服务，消除 telegram_bot 反向依赖并向下锁死架构棘轮基线',
      '播放/139 秒传 3 项提速修复：可选反代 8097 剥离 content-encoding 修解压错并加固连续重载端口释放；dl2_stream_proxy 新增可选 DL2_PROXY_PARALLEL 有界滑窗并行预取（含 stats 计数）；cas_rapid_upload 对齐 OpenList 修正 contentType 与分片字段',
      '方案 A 归位 & 电影卡降噪：系统设置精简「重命名正则规则」（清理孤儿 TransferSection.vue），跳过已转存归入追剧策略、CAS 下载模式归入 302 设置；电影订阅隐藏「未关联剧集」占位条',
    ],
  },
  {
    version: 'v2.39.5',
    tag: '架构重构底座 · 统一作业引擎 · 工作流归位整理',
    title: '后端架构重构 Batch A+B（统一短事务/网盘重试/惰性 gRPC/架构棘轮门禁/统一后台作业引擎）+ 「工作流编排」归位「整理」（零新迁移）',
    highlights: [
      'Batch A 底座与第 5 道静态门禁：session_scope / session_from_db 接入 drive_accounts 与 workflows（静默 except 净降至 220）；阿里/夸克/UC/迅雷收拢至基类 _request_with_retry；全仓消除顶层 import grpc；新增 check_architecture_bounds.py 锁定边界棘轮门禁',
      'Batch B 统一 BackgroundJobManager：全局有界线程池 + 按 namespace 待调度队列（零饥饿）、原子冲突保护与取消态精确停轮询，迁入系统自检与存量综艺重编号双试点并在 /api/system/overview 暴露作业池统计',
      '前端导航调整 & 验证基线：「工作流编排」由「系统」调回「整理」高频组；12 组回归 93/93、5 道静态门禁、OpenAPI 413 路由 Schema 零回归与 pnpm build 全绿',
    ],
  },
  {
    version: 'v2.39.4',
    tag: '手动重刮削内置快捷搜 TMDB',
    title: '「手动重匹配并刮削」弹窗内置快捷搜索 TMDB 并一键回填 ID / 标题 / 年份（零新迁移）',
    highlights: [
      'StrmScrapeSection.vue 弹窗内置快捷搜 TMDB 输入框，打开自动预填当前标题，支持海报/评分/类型徽标多候选直选并一键回填，免去切去 TMDB 官网手动查 ID',
    ],
  },
  {
    version: 'v2.39.3',
    tag: 'iOS 聚焦不放大 · 手机搜索弹窗精修',
    title: '修复 iOS Safari 聚焦搜索框强制放大网页与手机端快捷搜索弹窗过高（零新迁移）',
    highlights: [
      '移动端 <768px 全站输入框最小 font-size: 16px + viewport-fit=cover 根治 iOS Safari 自动放大',
      'CommandPalette.vue 移动端取消开窗即强弹键盘、收紧至 max-h-[46dvh] 并加显式 ✕ 关闭按钮',
    ],
  },
  {
    version: 'v2.39.2',
    tag: '系统设置 3 组 9 项精简 · 通知/缓存降噪',
    title: '系统设置二级子分类重组（4 组 11 项 → 3 组 9 项）+ 合并网络与连接 + 通知/缓存内部双页签降噪（零新迁移）',
    highlights: [
      '系统设置侧栏瘦身（3 组 9 项）：重组为「识别与规则 / 通知与搜索 / 网络与系统」，移除与运维中心重复的「安全与凭据」（旧 ?section=security 自动跳 /logs?tab=backup）并同步 CommandPalette 深链',
      '合并小页 & 拆分超长页：新增 NetworkAndConnectionsSection.vue 合并「出站代理 + OpenList」为「网络与连接」；NotificationsSection 拆为「推送渠道与企微 | 事件模板与浏览器推送」2 子 Tab',
      'CacheSection 收敛：原 4 个零碎子页合并为「缓存总览与清理（图片/分享/TMDB 一屏清理）| 数据库维护」2 子 Tab，OpenAPI 保持 413 路由，全部旧 ?section= 书签零破坏兼容',
    ],
  },
  {
    version: 'v2.39.1',
    tag: '手机端玻璃拟态胶囊底栏 · 6 项降噪联动',
    title: '手机端通透玻璃拟态弹性胶囊底栏 + 6 项二级功能区合并降噪 + 3 项轻量联动体验优化（零新迁移）',
    highlights: [
      '手机端玻璃拟态 UI：新增深 44% / 浅 56% 双主题玻璃 Token（22px 模糊 + 高光内描边），底部悬浮弹性展宽胶囊底栏 + 同材质二级菜单与 Ctrl+K 浮层，海报底部升级磨砂条 + 实色主按钮',
      '6 项二级区合并：STRM 运维 6→3、运维日志中心 6→4、115 磁力并入追剧任务、HDHive 并入资源搜索（订阅中心 8→6 Tab）、TG 监控 4→3、系统设置合并「转存与命名规则」，旧参数自动兼容跳转',
      '3 项轻量联动：「工作流编排」归入系统区让整理聚焦高频两项；规则/识别区互挂直达条；网盘文件浏览器新增一键「重整此目录」直达库内重整',
    ],
  },
  {
    version: 'v2.39.0',
    tag: '前端架构重组 · Ctrl+K 直达 · AI P0 与 F821 门禁',
    title: '主导航 17→12 项 + 全局 Ctrl+K 直达面板 + 复合页合并降噪 + AI 对话 500 根治 & 全仓 F821 静态门禁（零新迁移）',
    highlights: [
      '信息架构重构：主导航精简至 12 项，新增 Cmd/Ctrl+K 全局快捷面板（46 项直达入口 + 别名搜片）；合并「媒体库与刮削」「运维与日志中心」复合页，监控整理/302/订阅中心高频 Tab 全面降噪，旧深链零破坏',
      'AI P0 & 协议收口：修复 runtime.py session.id → int(sess.id) 导致的 Web/TG/企微 AI 对话 500；收窄 OpenCode 请求头并补 /responses MissingSessionID 自愈与 Anthropic /messages 并行 tool_result 合并',
      'F821 扫描门禁与单测：清零 telegram_capture / aliyun_adapter / drive_accounts / task_heartbeat 4 处 F821 符号，check_static_f823.py 集成 symtable 全仓 F821 门禁（0 命中），37/37 回归与 pnpm build 全绿',
    ],
  },
  {
    version: 'v2.38.4',
    tag: '指定文件夹三开关重整 · 综艺加更归 Season 00 / 排除',
    title: '媒体库指定文件夹「重命名 / 移动位置 / 定向重刮削」三开关自由组合 + Issue #4 综艺加更/衍生版独立归入 Season 00 或排除不入库（零新迁移）',
    highlights: [
      '指定文件夹三开关一站式重整（/api/library-repair/* & AI 工具）：新增 do_rename（可选改名）、do_move + 自定义 target_dir（可选移库或指定目录，拦截 / 与 .. 穿越）、do_scrape + scrape_overwrite（仅匹配本批次选中 .strm 精准重刮 NFO+海报），7 种非空组合自由搭配，并真正接通 refresh_emby 刷新外部媒体库',
      'GitHub Issue #4 彻底收口：新增 variety_extra_policy（same_season 同季 / season00 归入 Season 00 特别篇 / exclude 排除不入库）及自定义 variety_extra_keywords，不影响正片上/中/下；打通全局默认、单整理任务覆写、实时整理/NFO 回退查原季 TMDB 剧照与存量综艺异步重编号',
      '全链路验证：新增 test_v2384_features.py，35/35 关联测试、四道静态门禁（F823=0 / SWALLOW new=0）、OpenAPI 413 路由与 pnpm build 全绿（零新迁移）',
    ],
  },
  {
    version: 'v2.38.3',
    tag: '夸克 TV 302 · TG/企微/OpenCode · Issue #3/#5/#6 收口',
    title: '夸克 TV 302 与 L1~L4 分级/80T 异步 STRM + /dl/ Token + 旧 CASX 139 秒传 + TG 出站代理/企微菜单合一 + OpenCode Zen/Go + 移动分享链修复 + 综艺槽位 NFO + AI 32 工具（零新迁移）',
    highlights: [
      '播放/大库扫盘 & 移动分享链（Issue #5/#6）：QuarkAdapter 接通 TV OpenAPI 302 与多码率（Range>64M/无界走 8M 反代，新增 ?mode= 与 quark_metrics）；新增 80T 后台异步断点 STRM 同步、旧版 CASX 分片补齐（139 秒传）与 STRM 目录预览；修复 sanitize_shareurl() 保留移动 #/w/i/ 等分享路由',
      'TG/企微/通知 & AI 32 工具 & OpenCode（Issue #1/#3）：TG 统一复用「设置 → 出站代理」；通知页企微应用收发合一 + 自定义菜单；AI 智能体扩至 32 项工具（含通知/企微/账号日志运维抽屉）；新增 OpenCode Zen/Go 双预设与 MissingSessionID 自愈、/responses & /messages 自动回退',
      '综艺槽位 NFO + 移动 2026 签到 + 安全审计：新增 variety_episode_mode="slot" 与真实期号 NFO 刮削（修复 renumber_variety 崩溃），移动云盘接入 2026 新版 tyrzLogin 签到协议；22 项审计收口、OpenAPI 扩至 413 路由',
    ],
  },
  {
    version: 'v2.38.2',
    tag: '全量复审 20 项缺陷清零收口',
    title: 'v2.38.1 全量复审闭环（5 P1 + 7 P2 + 8 P3）：/dl2/ Failover 缓存键与热链亲和 + SSRF/Fake-IP/脱敏全面加固（零新迁移）',
    highlights: [
      'P1 播放与工作流/SSRF 修复：/dl2/ 按实际解析账号写入缓存键并在 SWRR/Smart 优先命中未冷却热缓存（消除 HEAD+Range 冷解析放大）；dl2_stream_proxy.py 刷链先建新流再关旧流防 StreamClosed；is_workflow_running() 绑定调用方 DB 引擎；8 个通知渠道补全发信期 DNS 复验与 allow_redirects=False',
      'P2/P3 安全脱敏与边界加固：Web Push 放行域名透明代理 Fake-IP（198.18.0.0/15）并强制 https:// 与禁重定向；备份快照与出站代理补全 authorization 及内嵌口令脱敏；企微白名单 UI 对齐默认拒绝并补全 allow_all_users 开关；全站 21 路由 119 处审计 IP 统一 get_client_ip(request)；图片代理禁 SVG + nosniff',
      '全仓质量验证：新增 test_v2382_audit_closure.py，全量 pytest tests -q 100% 全绿（0 失败），四道静态门禁（F823/错误目录/跨模块/吞错 baseline=223, new=0）与前端构建全绿，OpenAPI 保持 401 路由',
    ],
  },
  {
    version: 'v2.38.1',
    tag: '302 多号负载均衡 & 工作流防冲突',
    title: '/dl2/ 多账号权重负载均衡与智能最优选路 + 工作流防冲突方案 A + 「跨盘/本地同步」归入「网盘」分组（零新迁移）',
    highlights: [
      'dl2_redirect.py 与 dl302_settings.py 新增 priority / weighted_rr (平滑加权轮询) / smart (EWMA 耗时·错误率·401/429 冷却·非会员限速降权) 选路策略与 lsdir 缓存亲和，支持账号权重 0–100（0=仅故障备胎）与 GET /api/dl2/stats 遥测',
      '工作流新增 skip_post_actions 接管跳过任务自带 STRM/NFO/刷库/通知，POST /api/workflows/check-conflicts 实时检测轮询重叠、后置动作重复与 apply 绕过 dry_run 三类冲突风险',
      '导航新建一级「网盘」分组收拢「网盘账号」与「跨盘/本地同步」（保留 /sync 零破坏）；21 项单测与四道静态门禁全绿，OpenAPI 扩展至 401 路由',
    ],
  },
  {
    version: 'v2.38.0',
    tag: '全仓 28 项审计清零 & BigInteger 迁移',
    title: '全量代码与安全审计 28 项缺陷闭环：P0 企微/IM/导出脱敏 + P1 SSRF/反代/BigInteger + P2 并发/CAS/Emby/Alembic 零差异（新增 20260912_schema_align_bigint）',
    highlights: [
      'P0 安全与必崩收口：企微 AI 白名单默认拒绝 + IM 审批严格按 (channel, peer_id) 隔离防越权；修复 telegram_capture/offline_downloads/ai_agent 4 处签名字段；config-export?include_secrets=true 限制 user:write 并全表脱敏',
      'P1 SSRF/反代/模型迁移：proxy-image 禁用自动跳转防 SSRF + 413/415 流控与 128 分片锁；/dl2/ 先刷链再单键逐出、续传严格 206、.cas 加 ua_bucket、快缓加 account_id；新增 20260912_schema_align_bigint 升 monitor_file_records.size 为 BigInteger 与 Base.metadata 0 差异',
      'P2/P3 与全仓门禁：并发锁、CAS 限字节、Emby 去伪绿与防公式注入等 16 项全面收口；14 组回归、4 道静态门禁（SWALLOW new=0 / CROSS_MODULE issues=0）、OpenAPI/api.gen.ts 400 路由与前端构建全绿',
    ],
  },
  {
    version: 'v2.37.19',
    tag: '1600px 高清剧照背景 & 卡片精修',
    title: '登录页豆瓣背景升级 1600px 高清横版剧照 + 默认 0 模糊清晰直出 + 移除登录卡顶部多余细线（零新迁移）',
    highlights: [
      'login_background.py 优先并发拉取豆瓣相册 1600px 级横版高清剧照（view/photo/l，接近 16:9），无横版时自动升级高清 l_ratio_poster，告别宽屏拉伸发糊',
      '默认模糊度 blur_px 从 4 降为 0、遮罩从 0.42 调整为 0.32，呈现清晰通透的高清剧照质感（仍可在「设置 → 登录页外观」自由调节）',
      'LoginPage.vue 去除卡片顶部多余装饰细线；单测、四道静态门禁（SWALLOW new=0 / CROSS_MODULE issues=0）与前端构建全绿，OpenAPI 保持 400 路由',
    ],
  },
  {
    version: 'v2.37.18',
    tag: '登录页豆瓣海报背景 & D-52 面板',
    title: '登录页全局自定义背景（默认豆瓣热门影视海报）+ D-52 强制覆盖/dry_run 预演入口 + 脆性测试根治（零新迁移）',
    highlights: [
      '新增 /api/auth/login-background 与「设置 → 登录页外观」，默认轮播豆瓣热门/高分影视海报（站内缓存代理防外链），支持自定义 URL、纯色光晕、模糊/遮罩与轮播切换',
      '媒体库健康页补齐 D-52 「强制覆盖」开关与「预演补齐（dry_run）」只读按钮（展示预计新建/合并/覆盖计数与 planned_samples 样例）并完善事件模板 {applied}/{skipped}/{redundant}',
      '根治 test_a3_r284_preview_parallel_timeout_budget_and_cache 锁竞态假失败（连续 5/5 通过），单测 45/45 与四道静态门禁全绿，OpenAPI 扩展至 400 路由',
    ],
  },
  {
    version: 'v2.37.17',
    tag: '光鸭云盘直链实测修复',
    title: '光鸭云盘实机联测修复：修正 /dl2/guangya/ 官方直链接口 get_res_download_url + 非会员限额提示 + 空盘 0 B 展示（零新迁移）',
    highlights: [
      'guangya_adapter.py 新增 GuangyaClientLite.fs_download_url() 对接官方接口 POST /nd.bizuserres.s/v1/get_res_download_url（json={"fileId": fid}），修正旧参数与猜测路径',
      'get_download_info_by_fid() 透传 size 兼容 /dl2/ 0ms HEAD 元数据直出；清晰透出非会员大文件限制（code=254）中文原因；空盘自动补零显示 0 B / Total',
      '新增回归测试与四道静态门禁全绿（44/44），OpenAPI 保持 397 路由',
    ],
  },
  {
    version: 'v2.37.16',
    tag: 'D-52 MediaInfo 按字段补全 & 预演',
    title: 'D-52 收口：MediaInfo 同步缺码率侧车按字段补全 + dry_run 只读预演 + probe_missing 解耦（零新迁移）',
    highlights: [
      'mediainfo_sync.py 对已存在但缺有效 bit_rate 的 *-mediainfo.json 走按字段合并补全（merged）并保留自定义字段，完整侧车仍跳过',
      'POST /api/library-health/sync-mediainfo 新增 dry_run 只读预演模式（零落盘/零探测/零重扫），返回 would_create / would_merge / planned_samples',
      'probe_missing 与 overwrite 彻底解耦，无需覆写即可低频触发 Emby 探测补齐；OpenAPI 保持 397 路由',
    ],
  },
  {
    version: 'v2.37.15',
    tag: 'TG Bot 自然对话与直连 AI',
    title: 'Telegram 机器人自然上下文聊天回复修复 + 空闲自然语言直连 AI 智能体（零新迁移）',
    highlights: [
      'telegram_bot/handlers.py 收到 /命令或用户输入时一律清空旧 last_message_id 并在聊天底部发送新消息气泡回复（仅点内联按钮时原地刷新卡片），根治原地改顶部历史消息的卡顿体验',
      '空闲态私聊发送普通自然语言文字（且系统已启用 AI 智能体）时无需先输 /ai，直接自动进入多轮 AI 智能体对话并支持 inline 按钮审批',
      '新增回归测试 test_v23715_telegram_commands_and_chat_reply_as_new_messages 与四道静态门禁全绿，OpenAPI 保持 397 路由',
    ],
  },
  {
    version: 'v2.37.14',
    tag: '8 盘播放实测修复（夸克 / UC）',
    title: '夸克 /dl2/quark/ 补齐 import re + UC 等流式反代通道 HEAD 0ms 直出与 1B Range 回退（零新迁移）',
    highlights: [
      'quark_adapter.py 补齐模块级 import re，根治 resolve_download_by_path() 真机播放报 NameError → 502 DL2_UPSTREAM_FAILED；AST 全扫全部网盘适配器确认无遗漏',
      'dl2_stream_proxy.py 透传已知 file_size 时无 Range HEAD 0ms 直出 200 OK；未知大小遇 CDN 拒 HEAD (502/403/405) 自动回退 1B GET Range 探测，不误逐账号缓存',
      '新增回归测试与四道静态门禁全绿，OpenAPI 保持 397 路由',
    ],
  },
  {
    version: 'v2.37.13',
    tag: 'MediaInfo 同步 & TG/企微 AI & UC 扫码',
    title: 'Emby 一键补齐 MediaInfo + Telegram/企微 AI 智能体与诊断日志 + MTProto 会话保活 + UC 官方网页扫码自动得 Cookie（零新迁移）',
    highlights: [
      '媒体库健康新增 POST /api/library-health/sync-mediainfo：默认零网盘流量直接从 Emby MediaSources 补齐 *-mediainfo.json，支持限额低频触发 Emby 探测缺失项',
      'Telegram Bot 接入全局代理回退、双步诊断与诊断日志页签，升级 10 键控制台 + /ai 多轮智能体对话与 inline 审批，同步新增企业微信自建应用双向回调（WXBizMsgCrypt 零新依赖）',
      'MTProto 个人账号保存配置保留 session_string 防失效；UC 网盘升级 api.open.uc.cn 官方网页扫码自动拿 Cookie，收口失效的 123 短信入口；OpenAPI 扩展至 397 路由',
    ],
  },
  {
    version: 'v2.37.12',
    tag: '主开关联动 & 零限额检查 & D-51',
    title: '聚影/RE0 主开关↔自动签到三层联动 + GitHub 零限额版本检查回退 + D-51 天翼官方原生回收站查看与清空（零新迁移）',
    highlights: [
      '聚影/RE0 主开关关闭时自动置停每日签到开关并拦截 run_due_site_checkins，前端即时联动提示停用防撞 401/风控',
      'GET /api/health/version-check 支持 GITHUB_TOKEN，并在 api.github.com 403/429 时自动回退至 releases/latest 302 与 tags.atom 零限额通道',
      'D-51 收口：保留天翼 /_回收/ 软删隔离区，Trash 弹窗新增「官方原生回收站」切换栏与确认彻底删除（POST /trash/native-clean）；OpenAPI 392 路由',
    ],
  },
  {
    version: 'v2.37.11',
    tag: '聚影防风控 & GitHub 更新检查',
    title: '收紧聚影个人 API Key 单并发串行/低频抗风控 + 顶栏 GitHub 入口与在线版本检查（零新迁移）',
    highlights: [
      '聚影个人 API Key 新增进程级单并发串行锁（并发=1），详情扇出降为 1（普通）/ 2（深度），请求间隔拉大至 2.5–4.0s、每小时配额 40 次',
      '顶栏右侧新增 GitHub 图标直达 hufangchao123/cloudautostrm（有新版亮绿色提示圆点），新增 GET /api/health/version-check（10 分钟缓存 + 出站代理）',
      '用户菜单新增「检查版本更新」与「查看新版本」；回归 51/51 + 四道静态门禁全绿，OpenAPI 扩展至 391 路由',
    ],
  },
  {
    version: 'v2.37.10',
    tag: 'SIGSEGV 根治 & 天翼回收站',
    title: '修复 Alpine 线程栈 SIGSEGV 导致 /suggestions/verify 502 + 追剧表单防误关 + 天翼原生回收站定时清空（零新迁移）',
    highlights: [
      'app/main.py 提升新线程栈至 2 MiB（threading.stack_size）并开启 faulthandler，share_preview_batch 加单账号适配器锁，根治 Alpine musl 并发崩溃 502',
      'CreateTaskSheet 遮罩防误关未保存新建表单，ResourceSearchDialog 校验异常保留可选，聚影搜索区分 401 Key 无效与 403 WAF 风控',
      '新增天翼云盘原生回收站（listRecycleBinFiles + CLEAR_RECYCLE）按保留天数定时自动清空，保留 /_回收/ 防误删；回归 30/30 全绿',
    ],
  },
  {
    version: 'v2.37.9',
    tag: 'UI 排版对齐 & 手册同步',
    title: 'Telegram 监控与订阅中心宽屏居中修复 + 站内用户手册升级 + 离线直链私有网段拦截（零新迁移）',
    highlights: [
      'TelegramPage 与 SubscriptionsHubPage 统一接入 max-w-7xl 居中容器、标准页头图标与胶囊标签栏，解决宽屏贴边失衡问题',
      '站内用户手册 DocsPage.vue 全面同步至 v2.37.9：新增追剧与 115 离线、Telegram 监控、监控整理与媒体库健康 3 大章节，并清除已下线 Go dl302 口径',
      '115 离线直链主机校验 _is_blocked_direct_host() 补齐 ip.is_private (10/8, 172.16/12, 192.168/16)、保留/多播与 *.local 拦截，与全站 net_safety 一致',
    ],
  },
  {
    version: 'v2.37.8',
    tag: '115 离线直链放开',
    title: 'D-39 放开 115 离线下载 HTTP(S) / ed2k / FTP 直链与按网盘能力分协议校验（零新迁移）',
    highlights: [
      '115 网盘离线下载在原有磁力之外正式放开 http://、https://、ed2k:// 与 ftp:// 直链，query_offline 同步兼容 info_hash 与 URL 回退匹配',
      '后端按账号 offline_supported_schemes 分盘隔离校验，拦截空主机及 localhost/回环/链路本地地址（400 OFFLINE_URL_INVALID）防 SSRF；纯磁力盘保持 OFFLINE_MAGNET_REQUIRED',
      '前端 OfflineTasksSection 动态放开提示与校验规则，四道静态门禁全绿、回归 29/29 + 6/6 全通过、OpenAPI 保持 390 路由',
    ],
  },
  {
    version: 'v2.37.7',
    tag: '已完结口径 & CloudSaver',
    title: '追剧「已完结」精准口径（绝不误停待搜源）+ CloudSaver 25s 读超时与 60s 短熔断 + 默认分类规则日韩剧统一',
    highlights: [
      '任务卡片新增 subscription_completed：电影需 TMDB 已上映且存在实际转存记录才进「已完结」（未转存显示「已上映」/「全集已出」留在「进行中」），stop-completed 二次把关绝不误停待补链任务',
      '自建搜索源 CloudSaver 读超时从 8s 放宽至 25s（支持 CLOUDSAVER_READ_TIMEOUT_SECONDS=3..120 覆盖），自建源（cloudsaver / pansou）熔断窗口由 10 分钟缩短至 60s',
      '新用户空库默认分类规则第 7 条统一为「日韩剧」（电视剧/日韩剧），绝不覆盖存量用户自定义分类规则',
    ],
  },
  {
    version: 'v2.37.1 ~ v2.37.6',
    tag: 'D-12 分档健康 & 115 回收站',
    title: 'D-12 分辨率分档健康巡检 + 115 回收站定时清空 + 完结自删 + D-46/47 115 秒传 + 库内重整异步引擎 + 全仓防封号限流',
    highlights: [
      'D-12 媒体库健康方案 B 按 UHD/FHD/SD 分档码率阈值并支持 .healthignore 与「质量未知（仅提示）」分桶；TMDB 关联搜索支持 movie+tv multi 同搜；115 原生回收站支持查看/还原及 03:15 定时清空',
      '彻底根治 D-46 115 initupload token invalid 与 D-47 跨盘 cas_hash_cache 零下载秒传；追剧支持「完结自删任务」开关并覆盖卡片运行/批量/停止已完结全入口',
      '库内重整升级异步有界作业防卡死，全仓 5 项网盘/搜源/TG 并发限流与 429 退避防封号加固，全量回归零新迁移',
    ],
  },
  {
    version: 'v2.37.0',
    tag: '115 上传与误删防线',
    title: '纯 Python 115 原生上传器 + 115/阿里真实移动核验 + STRM 子集禁删保护 + 图片 sidecar 清理',
    highlights: [
      'D-37：新增纯 Python 115 原生上传器（ECDH P-224 + AES-128-CBC + 纯 Python LZ4 4.0 秒传 + OSS 分片回调），跨盘搬运/同步支持 115 目标',
      'D-43 / D-41 / D-42：实现 115/阿里云盘真实文件移动与目标 ls_dir 落地核验；/strm/sync 指定 account_ids 子集时精准隔离防跨账号误删，删孤儿同步清空残余剧集海报',
      'D-40 / D-44：修复路径先验把「未分类」目录当强信号锁死问题；回收站清理对不支持接口清空的网盘（如 115）明示跳过原因；受影响回归 86 passed / 0 failed',
    ],
  },
  {
    version: 'v2.36.7',
    tag: '扫码轮询加固',
    title: '扫码登录串行退避轮询 + 115 短超时缓存 + UC TV 扫码等待态修复',
    highlights: [
      'D-32：扫码轮询由固定 setInterval 改为带代际令牌的串行 setTimeout + 指数退避重试，115 上游超时降至 3.5s 并新增 ?wait=0 状态缓存',
      'D-33 / D-34：未完成扫码直接点保存先做中文引导拦截；UC TV 扫码首轮 HTTP 400 errno 11003 正确识别为等待确认，不再误报错误',
      'OpenAPI 保持 388 路由，新增 3 条回归单测且全部 4 道静态门禁全绿',
    ],
  },
  {
    version: 'v2.36.5 ~ v2.36.6',
    tag: '全绿收口与防错',
    title: '649 条全量测试 0 失败 + CAS 跨账号 MD5/128KiB 校验 + 50 万目录分片续扫',
    highlights: [
      'CAS 跨账号落盘取消宽松复用，强制核对 MD5 且试算支持前 128 KiB 抽样验真；全量扫盘未完成禁止删孤儿 .strm',
      '超大网盘支持按 10,000 目录分片断点续扫（最高 50 万目录），显式点名搜索源支持「仍要强制尝试」',
      '修复 RE0 签到兼容读取并消除并发测试多线程 Session 偶发竞态，全量 pytest 649 passed / 0 failed',
    ],
  },
  {
    version: 'v2.36.0 ~ v2.36.4',
    tag: '更多片源与首扫',
    title: '115 磁力订阅 + 离线去广告 + TG 监控 + 聚影/RE0 + 搜索短路与大盘防风控',
    highlights: [
      '新增 Torznab / Magnet RSS 磁力订阅源 + 聚影/RE0/HDHive 每日 08:17 自动签到 + 搜索源 drive_scopes 零请求短路',
      '独立 /telegram 页面支持 Bot 与 telethon MTProto 个人号验证码/2FA 登录勾选群组频道实时抓链',
      '大盘首次全扫并发闸门（默认 2）+ 115 保守速率（0.5 req/s）+ 每 20 目录原子 Checkpoint 断点续扫',
    ],
  },
  {
    version: 'v2.33.0 ~ v2.35.1',
    tag: '纯 Python 提速',
    title: '删掉 84MB Go dl302 + 夸克/UC 8 MiB 满速流 + 12 表 Fernet 加密 + 4 道 AST 门禁',
    highlights: [
      '彻底移除闭源 Go /app/dl302，精简为 Uvicorn + Nginx 双进程；夸克/UC/光鸭自动切片为 8 MiB 有界窗口流 + 备号自动切源',
      '全 10 大网盘默认启用 Fernet 落库加密，支持「一键加密存量明文」与坏密文一键安全清理',
      '自定义插件支持在线干跑测试 + 近 20 条日志查看，全仓 4 道静态 AST 门禁常驻校验',
    ],
  },
  {
    version: 'v2.29.0 ~ v2.32.0',
    tag: 'AI 与 CAS 底座',
    title: 'AI 智能体助手（24 工具）+ 自研 /dl2/ 8 盘播放 + Native CAS 秒传引擎',
    highlights: [
      '内置 AI 智能体助手（/agent + 悬浮抽屉），支持 24 项业务工具与只读/写入/删除三档安全审批',
      '打通天翼/115/移动/123/阿里云盘 5 盘真 302 与夸克/UC/光鸭 3 盘流式反代，支持 4 盘手机号短信登录',
      '上线纯 Python 单遍流式多哈希 Native CAS 引擎与自定义插件 5 层防瘫痪护栏',
    ],
  },
]

const envVars = [
  { name: 'TZ', def: 'Asia/Shanghai', desc: '容器与 Cron 调度时区，直接决定定时任务与日志时间戳' },
  { name: 'DB_DRIVER', def: 'sqlite', desc: '数据库驱动，可选 sqlite 或 mysql（大库推荐 mysql）' },
  { name: 'DRIVE_CREDENTIALS_ENCRYPT_ALL', def: '1', desc: 'v2.33 起默认 1，全 10 盘凭据 Fernet 密文落库并兼容旧明文' },
  { name: 'DRIVE_ACCOUNT_LSDIR_SCAN_MAX_CONCURRENCY', def: '2', desc: '跨账号全局扫盘最大并发闸门，防大盘首扫压垮网盘接口' },
  { name: 'REVERSE_PROXY_302_ENABLED', def: '0', desc: '是否启用可选纯 Python Emby/Jellyfin 播放器反代 302 插件' },
  { name: 'SOFT_DELETE_KEEP_DAYS', def: '30', desc: '天翼等永久删除网盘软删除隔离区 /_回收/ 保留天数' },
  { name: 'CLOUDSAVER_READ_TIMEOUT_SECONDS', def: '25', desc: 'v2.37.7 新增：自建 CloudSaver 搜源读超时上限（范围 3..120s），自建源熔断缩短为 60s' },
]
</script>

<template>
  <section id="changelog" class="t-border relative scroll-mt-20 border-t py-20 lg:py-28">
    <div class="mx-auto max-w-7xl px-4 sm:px-6 lg:px-8">
      <div class="grid gap-10 lg:grid-cols-12">
        <div class="lg:col-span-7">
          <div class="mb-6 flex items-center justify-between gap-4">
            <div>
              <div class="t-accent-text inline-flex items-center gap-2 text-xs font-bold uppercase tracking-wider">
                <History class="h-4 w-4" />
                CHANGELOG · 最近几个版本改了什么
              </div>
              <h2 class="t-ink mt-2 text-2xl font-bold tracking-tight sm:text-3xl">
                更新记录（最新 v2.60.2）
              </h2>
            </div>
            <button
              type="button"
              class="t-subbox-alt t-ink t-border inline-flex shrink-0 items-center gap-1 rounded-full border px-3.5 py-1.5 text-xs font-semibold shadow-2xs transition hover:border-emerald-600/40"
              @click="showAllVersions = !showAllVersions"
            >
              {{ showAllVersions ? '收起早期里程碑' : '展开全部里程碑' }}
              <ChevronDown class="h-3.5 w-3.5 transition-transform" :class="showAllVersions ? 'rotate-180' : ''" />
            </button>
          </div>

          <div class="space-y-3">
            <div
              v-for="(rel, idx) in showAllVersions ? releases : releases.slice(0, 3)"
              :key="rel.version"
              class="glass-card rounded-2xl p-5"
            >
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="flex items-center gap-2.5">
                  <span
                    class="rounded-full px-2.5 py-0.5 font-mono text-xs font-semibold"
                    :class="idx === 0 ? 'cinema-gold-btn' : 't-subbox t-ink t-border border'"
                  >
                    {{ rel.version }}
                  </span>
                  <span class="t-muted text-xs font-medium">{{ rel.tag }}</span>
                </div>
              </div>
              <h3 class="t-ink mt-2 text-sm font-bold">{{ rel.title }}</h3>
              <ul class="t-body mt-2.5 space-y-1 text-xs leading-relaxed">
                <li v-for="h in rel.highlights" :key="h" class="flex items-start gap-2">
                  <span class="mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full bg-emerald-500" />
                  <span>{{ h }}</span>
                </li>
              </ul>
            </div>
          </div>
        </div>

        <div class="lg:col-span-5">
          <div class="mb-6">
            <div class="inline-flex items-center gap-2 text-xs font-bold uppercase tracking-wider text-amber-600 dark:text-[#e6bf73]">
              <Sliders class="h-4 w-4" />
              ENV REFERENCE · 常用环境变量速查
            </div>
            <h2 class="t-ink mt-2 text-2xl font-bold tracking-tight sm:text-3xl">
              核心调优参数
            </h2>
          </div>

          <div class="glass-card overflow-hidden rounded-2xl">
            <div class="t-border divide-y">
              <div v-for="env in envVars" :key="env.name" class="p-4">
                <div class="flex items-center justify-between gap-2">
                  <code class="t-ink font-mono text-xs font-bold">{{ env.name }}</code>
                  <span class="t-badge-accent rounded border px-2 py-0.5 font-mono text-[10px] font-semibold">
                    默认: {{ env.def }}
                  </span>
                </div>
                <p class="t-muted mt-1.5 text-xs leading-relaxed">{{ env.desc }}</p>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </section>
</template>
