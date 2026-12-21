import type { Component } from 'vue'
import {
  Activity,
  Archive,
  Bell,
  BookOpen,
  Bot,
  CalendarClock,
  Clapperboard,
  CopyCheck,
  Database,
  Disc3,
  FileCode2,
  FileSearch,
  Film,
  FolderSync,
  FolderTree,
  Globe,
  HardDrive,
  Home,
  Image as ImageIcon,
  ListChecks,
  Network,
  PlayCircle,
  Puzzle,
  Radar,
  Radio,
  RefreshCw,
  Rss,
  ScrollText,
  Search,
  ShieldCheck,
  Sparkles,
  Users,
  Wand2,
  Workflow,
} from 'lucide-vue-next'
import {
  AUDIT_READ,
  DRIVE_ACCOUNT_READ,
  NOTIFY_READ,
  PLUGIN_READ,
  SYNC_READ,
  TASK_READ,
  USER_READ,
} from '@/constants/permissions'
import { hasPermission } from '@/lib/permission'

export type QuickCommandEntry = {
  id: string
  group: string
  label: string
  desc: string
  to: string
  keywords: string[]
  icon: Component
  permission: string | string[] | null
}

export type SettingsSearchShortcut = {
  id: string
  label: string
  tabLabel: string
  section: string
  sub?: string
  channel?: string
  builtin?: string
  path?: string
  keywords: string[]
  permission?: string | string[] | null
}

export const QUICK_COMMANDS: QuickCommandEntry[] = [
  // 核心工作台 & 追剧
  { id: 'home', group: '常用入口', label: '首页工作台', desc: '海报墙、运行 KPI、网盘容量与今日播出日历', to: '/', keywords: ['首页', 'home', '大盘', '海报'], icon: Home, permission: null },
  { id: 'tasks', group: '追剧与发现', label: '追剧任务与 115 离线下载', desc: '管理分享链接追剧转存、全局调度策略与 115 离线下载 / 广告过滤', to: '/tasks', keywords: ['追剧', '任务', '转存', '跳过已转存历史', '分享', '离线', '115', '磁力', '广告过滤', 'tasks'], icon: Film, permission: TASK_READ },
  { id: 'discover', group: '追剧与发现', label: '影视发现', desc: '搜索 TMDB / 豆瓣热门影视并一键建追剧任务', to: '/discover', keywords: ['发现', '搜片', '热门', '电影', '电视剧', 'discover'], icon: Search, permission: TASK_READ },
  { id: 'subscriptions', group: '追剧与发现', label: '自动订阅（多源发现 / 磁力 / 求片）', desc: '统一管理豆瓣 / 关键词 / RSS / TMDB 榜单 / MoviePilot / 115 磁力订阅与协作求片审批', to: '/subscriptions', keywords: ['订阅', '自动订阅', '豆瓣', 'rss', '关键词', 'moviepilot', '磁力订阅', '求片', '榜单'], icon: Rss, permission: TASK_READ },
  { id: 'telegram', group: '系统设置', label: '设置 · Telegram 机器人与群组监控', desc: '配置 TG 机器人、个人号 MTProto 频道监听与捕获诊断', to: '/settings?section=notifications&channel=telegram', keywords: ['telegram', 'tg', '机器人', '频道', 'mtproto', '监控'], icon: Radio, permission: [NOTIFY_READ, TASK_READ] },
  { id: 'agent', group: '常用入口', label: 'AI 智能体助手（全屏）', desc: '自然语言运维排查、追剧整理与审批执行', to: '/agent', keywords: ['ai', 'agent', '助手', '智能体', '对话'], icon: Bot, permission: TASK_READ },

  // 整理中心
  { id: 'org-records', group: '整理中心', label: '整理记录（云盘 + 本地总账）', desc: '查看所有追剧转存与监控整理历史，一键重新整理、AI 辅助或三档防复活清理', to: '/organize/records', keywords: ['整理记录', '历史', '重新整理', '彻底删除', '防复活', 'records'], icon: ListChecks, permission: TASK_READ },
  { id: 'org-files', group: '整理中心', label: '文件管理（多网盘 + 本地目录）', desc: '统一浏览网盘与本地媒体目录，零风控两层搜索、手动整理、批量重整与综艺重编', to: '/organize/files', keywords: ['文件管理', '网盘浏览', '搜索', '本地目录', 'files'], icon: FolderTree, permission: TASK_READ },
  { id: 'org-repair', group: '整理中心', label: '文件管理 · 存量目录手动整理', desc: '进入文件管理选中目录点「整理」，按需执行重命名、移动或定向刮削', to: '/organize/files', keywords: ['重整', '库内重整', '手动整理', '重命名', '移动', '指定文件夹', '重刮削', 'repair'], icon: FolderSync, permission: TASK_READ },
  { id: 'org-variety', group: '整理中心', label: '文件管理 · 存量综艺编集重命名', desc: '进入文件管理选中综艺目录点「整理」，支持按发布时间顺延或 Emby 槽位重编', to: '/organize/files', keywords: ['综艺重编', '重编号', '槽位', '加更版', 'season 00', 'renumber'], icon: Sparkles, permission: TASK_READ },
  { id: 'org-redundant', group: '整理中心', label: '文件管理 · 整理冗余区', desc: '查看和清理重复/洗版移入的冗余文件', to: '/organize/files?tab=redundant', keywords: ['冗余', '重复', '洗版', 'redundant'], icon: Archive, permission: TASK_READ },
  { id: 'org-directories', group: '整理中心', label: '监控整理', desc: '集中管理自动监控整理目录卡、源路径、入库目标库与后处理', to: '/organize/directories', keywords: ['监控', '监控整理', '目录监控', '整理目录', '整理任务', '监控目录'], icon: Radar, permission: TASK_READ },
  { id: 'workflows', group: '整理中心', label: '可视化工作流', desc: '串联追剧、整理、STRM、媒体库巡检与通知', to: '/workflows', keywords: ['工作流', '自动化', '定时', '编排', 'workflows'], icon: Workflow, permission: TASK_READ },

  // 网盘存储与 STRM
  { id: 'drives', group: '网盘存储', label: '网盘账号管理', desc: '115 / 夸克 / UC / 阿里云 / 天翼 / 移动 / 123 / 光鸭账号、扫码与缓存路径', to: '/drives', keywords: ['网盘', '账号', '115', '夸克', 'uc', '天翼', '移动', '阿里', '扫码', 'cookie', 'drives'], icon: HardDrive, permission: DRIVE_ACCOUNT_READ },
  { id: 'dl302-routing', group: '网盘存储', label: '分流与风控', desc: '多账号分流、115 防风控、后台铺片、缓存清理与网盘调优', to: '/drives/routing', keywords: ['多账号', '分流', '防风控', '115', '子号', '清理', '冷却', 'routing', '出口 IP'], icon: ShieldCheck, permission: TASK_READ },
  { id: 'dl302-strm', group: '网盘存储', label: 'STRM 同步与运维', desc: '全量/增量/断点续扫 STRM 同步、各网盘目录缓存状态与删源即时联动', to: '/drives/strm', keywords: ['strm', '生成', '同步', '缓存', '80t', '断点', '删源'], icon: FileCode2, permission: TASK_READ },
  { id: 'sync', group: '网盘存储', label: '跨盘 / 本地同步', desc: '配置云盘间互传、本地目录上传下载同步任务', to: '/sync', keywords: ['同步', '跨盘', '本地同步', '搬运', 'sync'], icon: RefreshCw, permission: SYNC_READ },

  // 运维与日志
  { id: 'ops-logs', group: '运维与日志', label: '运行日志中心', desc: '按模块（网盘/追剧/整理/通知）排查实时任务与失败原因', to: '/logs?tab=logs', keywords: ['日志', '运行日志', '报错', '排错', 'logs'], icon: ScrollText, permission: TASK_READ },
  { id: 'dl302-analytics', group: '运维与日志', label: '播放记录、播种大盘与质量分析', desc: '查看 302 命中率、跨盘/子号播种大盘、严格 302 实时绑定与播放明细筛选', to: '/logs?tab=playback', keywords: ['播放记录', '播放统计', '播放日志', '播放质量', '遥测', '播种', '播种大盘', 'seeding', '严格302', 'analytics'], icon: PlayCircle, permission: TASK_READ },
  { id: 'ops-calendar', group: '运维与日志', label: '调度管理与 24h 日历', desc: '一键暂停/恢复全部后台自动调度，查看未来 24 小时定时任务分布与冲突告警', to: '/logs?tab=scheduler', keywords: ['调度', '日历', '定时', '错峰', '暂停调度', 'cron', 'scheduler', 'quota'], icon: CalendarClock, permission: TASK_READ },
  { id: 'ops-probes', group: '运维与日志', label: '系统健康探针与自检', desc: '检查数据库、302 播放引擎、网盘、TMDB、AI 与媒体库连通状态', to: '/logs?tab=probes', keywords: ['探针', '健康检查', '自检', 'probes', 'health'], icon: Activity, permission: TASK_READ },
  { id: 'ops-diagnostics', group: '运维与日志', label: '诊断模式、一键诊断包与实时写锁', desc: '开启 DEBUG 诊断日志镜像、查看实时写入协调锁并下载脱敏诊断包 ZIP', to: '/logs?tab=diagnostics', keywords: ['诊断', 'debug', '日志', '诊断包', 'zip', '排障', '写锁', 'diagnostics'], icon: Activity, permission: AUDIT_READ },
  { id: 'ops-backup', group: '运维与日志', label: '一键备份恢复与配置导入导出', desc: '创建 SQLite 备份快照、导出声明式配置与会话管理', to: '/logs?tab=backup', keywords: ['备份', '恢复', '导出', '快照', 'backup'], icon: Archive, permission: AUDIT_READ },
  { id: 'ops-cache', group: '运维与日志', label: '缓存与数据库维护', desc: '管理内存与缓存档位、代理图片/分享/TMDB 缓存与 SQLite 数据库维护', to: '/logs?tab=cache', keywords: ['缓存', 'cache', 'lsdir', '清理', '数据库', '维护', '内存', '内存档位', '缓存档位'], icon: Database, permission: TASK_READ },
  { id: 'ops-audit', group: '运维与日志', label: '系统审计日志', desc: '追溯用户登录、配置修改与高危操作记录', to: '/logs?tab=audit', keywords: ['审计', 'audit', '操作记录'], icon: ShieldCheck, permission: AUDIT_READ },

  // 系统设置（按使用频率排序）
  { id: 'media-scrape', group: '系统设置', label: '设置 · 媒体库连接与刮削补全（Emby / 飞牛 / NFO）', desc: '关联 Emby / Plex / 飞牛自动刷库、本地 STRM 刮削 NFO 海报与媒体库工具', to: '/settings?section=media_library&sub=targets', keywords: ['刮削', '补全', 'nfo', '海报', 'emby', 'plex', '飞牛', '媒体库'], icon: FileSearch, permission: TASK_READ },
  { id: 'media-dedup', group: '系统设置', label: '设置 · 网盘媒体库重复去重（同哈希/同体积 + 同步清 STRM）', desc: '精准筛查网盘同哈希同体积重复影片，移入回收站并 0 秒同步删除 .strm 与空目录', to: '/settings?section=media_library&sub=dedup', keywords: ['去重', '重复', '哈希', 'hash', 'dedup', '清理重复', '释放空间'], icon: CopyCheck, permission: TASK_READ },
  { id: 'media-bluray', group: '系统设置', label: '设置 · 蓝光原盘自动识别与一键归集（BDMV / .iso）', desc: '识别混在普通电影目录的 BDMV 文件夹与 .iso 原盘，一键整目录迁移至蓝光原盘目录', to: '/settings?section=media_library&sub=bluray', keywords: ['蓝光', '原盘', 'bdmv', 'iso', 'bluray', '归集', '迁移'], icon: Disc3, permission: TASK_READ },
  { id: 'dl302-config', group: '系统设置', label: '设置 · 播放与 302 策略（夸克三模式 / 123 / 光鸭 / 跨盘秒传 / 反代）', desc: '302 路由探针、夸克全场景转码 302、123/光鸭传输兜底与进阶引擎', to: '/settings?section=dl302', keywords: ['302', '直链', '夸克', '123', '光鸭', '加速', 'token', '播放', 'cas', '反代', '测速', '探针'], icon: Globe, permission: TASK_READ },
  { id: 'set-license', group: '系统设置', label: '设置 · 授权与版本（激活 / 规则词典热更新）', desc: '管理 Pro 授权激活、1 台设备席位、离线证书导入与签名规则词典热更新', to: '/settings?section=system&sub=license', keywords: ['授权', '版本', '激活', 'license', 'pro', '席位', '离线证书', '规则词典', '热更新'], icon: ShieldCheck, permission: TASK_READ },
  { id: 'set-category-rules', group: '系统设置', label: '设置 · 分类规则（电影 / 剧集二级分流）', desc: '按 TMDB 类型、语种与产地配置自动分流子目录规则', to: '/settings?section=category_rules', keywords: ['分类规则', '二级分类', '电影', '剧集', '综艺', '动画', 'category'], icon: FolderTree, permission: TASK_READ },
  { id: 'set-regex', group: '系统设置', label: '设置 · 识别与命名中心（纠正词 / 命名风格 / 分版）', desc: '可视化管理片名纠正词表、全站输出命名风格、多套自定义模板与综艺特别篇策略', to: '/settings?section=magic_regex', keywords: ['正则', '魔法规则', 'regex', '重命名规则', '命名', '识别测试', '纠正词', '自定义模板'], icon: Wand2, permission: TASK_READ },
  { id: 'set-tmdb', group: '系统设置', label: '设置 · TMDB 刮削接口', desc: '配置 TMDB API Key 与默认刮削语言', to: '/settings?section=engines&sub=tmdb', keywords: ['tmdb', 'api key', '模板', '刮削key'], icon: Clapperboard, permission: TASK_READ },
  { id: 'set-ai', group: '系统设置', label: '设置 · AI 模型配置（OpenCode / OpenAI）', desc: '配置整理兜底、AI 看图识片与 AI 智能体模型', to: '/settings?section=engines&sub=ai', keywords: ['ai', 'llm', 'opencode', 'deepseek', 'openai', '模型', '看图'], icon: Bot, permission: TASK_READ },
  { id: 'set-notify', group: '系统设置', label: '设置 · 通知渠道与企微应用', desc: '企业微信应用（推送+双向AI+自定义菜单）、TG/飞书/Bark 等通知', to: '/settings?section=notifications', keywords: ['通知', '企微', '企业微信', '菜单', '飞书', 'bark', '推送'], icon: Bell, permission: [NOTIFY_READ, TASK_READ] },
  { id: 'set-search', group: '系统设置', label: '设置 · 资源搜索源', desc: '配置聚影、RE0、盘搜与 Telegram 频道资源搜索接口', to: '/settings?section=engines&sub=search', keywords: ['资源搜索', '聚影', 're0', '盘搜', 'search'], icon: Search, permission: TASK_READ },
  { id: 'set-proxy', group: '系统设置', label: '设置 · 出站网络代理', desc: '统一管理 TMDB、Telegram、AI、通知的出站代理', to: '/settings?section=system&sub=network', keywords: ['代理', '出站代理', 'proxy', 'socks5', '科学', '网络'], icon: Network, permission: TASK_READ },
  { id: 'set-plugins', group: '系统设置', label: '设置 · 插件扩展中心', desc: '管理官方内建扩展模块、自定义扩展插件与精选配方市场（含 Emby 观影周报）', to: '/settings?section=plugins', keywords: ['插件', 'plugin', '扩展', '观影周报', 'emby', 'jellyfin'], icon: Puzzle, permission: [PLUGIN_READ, TASK_READ, SYNC_READ] },
  { id: 'ext-edge-gateway', group: '系统设置', label: '扩展 · 外部 302 边缘网关 (strmedge)', desc: '配对与管理外部边缘网关节点、心跳监测与失效推送', to: '/settings?section=plugins&builtin=edge_gateway', keywords: ['边缘网关', 'strmedge', 'edge', '节点', '配对', '302'], icon: Network, permission: TASK_READ },
  { id: 'ext-site-checkin', group: '系统设置', label: '扩展 · 站点每日自动签到（聚影 / RE0 / HDHive）', desc: '集中管理聚影、RE0 与 HDHive 多账号每日自动签到', to: '/settings?section=plugins&builtin=site_checkin', keywords: ['签到', '自动签到', 'hdhive', '聚影', 're0', 'checkin'], icon: CalendarClock, permission: TASK_READ },
  { id: 'ext-library-health', group: '系统设置', label: '扩展 · 媒体库健康巡检与周报', desc: '只读体检重复、低码率、无字幕、无封面与命名规范，支持导出与周报', to: '/settings?section=plugins&builtin=library_health', keywords: ['健康', '健康周报', '巡检', '体检', '低码率', '缺字幕', 'library_health'], icon: Activity, permission: TASK_READ },
  { id: 'sync-openlist', group: '跨盘同步', label: '跨盘同步 · OpenList 服务连接配置', desc: '配置跨盘与本地同步使用的 OpenList 服务地址与令牌', to: '/sync?openlist=1', keywords: ['openlist', 'alist', '挂载', '跨盘同步'], icon: Network, permission: [SYNC_READ, TASK_READ] },
  { id: 'set-login-bg', group: '系统设置', label: '设置 · 登录页外观', desc: '自定义登录页豆瓣剧照背景、模糊度与轮播', to: '/settings?section=system&sub=appearance', keywords: ['登录页', '背景', '外观', '壁纸'], icon: ImageIcon, permission: TASK_READ },
  { id: 'users', group: '系统设置', label: '用户与 RBAC 权限管理', desc: '管理多用户账号、角色与细粒度权限', to: '/users', keywords: ['用户', '权限', 'rbac', '角色', 'users'], icon: Users, permission: USER_READ },
  { id: 'docs', group: '帮助', label: '说明文档与使用手册', desc: '查看正则、TMDB、302、跨盘秒传、网盘路径与 AI 助手完整文档', to: '/docs', keywords: ['文档', '帮助', '说明', '教程', 'docs'], icon: BookOpen, permission: null },
]

export const SETTINGS_SEARCH_SHORTCUTS: SettingsSearchShortcut[] = [
  {
    id: 'media_library_targets',
    label: 'Emby / Jellyfin / Plex / 飞牛媒体库连接与刷库',
    tabLabel: '媒体库与刮削补全',
    section: 'media_library',
    sub: 'targets',
    keywords: ['媒体库', 'emby', 'jellyfin', 'plex', '飞牛', '刷库', '连接', '路径映射', 'targets'],
  },
  {
    id: 'media_library_scrape',
    label: 'NFO 简介与海报本地刮削补全',
    tabLabel: '媒体库与刮削补全',
    section: 'media_library',
    sub: 'scrape',
    keywords: ['nfo', '刮削', '补全', '海报', '图片', 'scrape'],
  },
  {
    id: 'media_library_dedup',
    label: '网盘媒体库重复影片去重',
    tabLabel: '媒体库与刮削补全',
    section: 'media_library',
    sub: 'dedup',
    keywords: ['去重', '重复', '哈希', '清理重复', 'dedup'],
  },
  {
    id: 'media_library_bluray',
    label: '蓝光原盘（BDMV / ISO）自动识别与归集',
    tabLabel: '媒体库与刮削补全',
    section: 'media_library',
    sub: 'bluray',
    keywords: ['蓝光', '原盘', 'bdmv', 'iso', 'bluray', '归集'],
  },
  {
    id: 'dl302',
    label: '302 路由 / 播放加速与一键探针测速',
    tabLabel: '播放与 302',
    section: 'dl302',
    sub: 'routes',
    keywords: ['302', '直链', '路由', '播放', 'token', 'dl2', '加速', '片头缓存', 'lru', '预读', '测速', '探针'],
  },
  {
    id: 'dl302_quark',
    label: '网盘专属播放策略（123 / 光鸭传输兜底与夸克三模式）',
    tabLabel: '播放与 302',
    section: 'dl302',
    sub: 'quark',
    keywords: ['网盘专属', '123', '123pan', '光鸭', 'guangya', '中转', '夸克', 'quark', '转码', 'tv', '防限速', '原画', '302'],
  },
  {
    id: 'dl302_cas',
    label: '跨盘秒传管理',
    tabLabel: '播放与 302',
    section: 'dl302',
    sub: 'cas',
    keywords: ['cas', '秒传', '进阶', '迁移', '哈希缓存'],
  },
  {
    id: 'dl302_proxy',
    label: '进阶引擎 · 8097 播放器透明反代',
    tabLabel: '播放与 302',
    section: 'dl302',
    sub: 'proxy',
    keywords: ['反代', '8097', 'proxy', '进阶', '劫持', '播放器'],
  },
  {
    id: 'category_rules',
    label: '影视分类规则（电影 / 剧集二级分流）',
    tabLabel: '分类规则',
    section: 'category_rules',
    keywords: ['分类', '规则', '动画', '国产剧', '综艺', '分流', '二级分类', 'category'],
  },
  {
    id: 'magic_regex',
    label: '全站片名纠正 / 命名模板 / 综艺策略',
    tabLabel: '识别与命名',
    section: 'magic_regex',
    keywords: ['识别', '命名', '正则', '魔法', '纠正', '词表', '试认', '综艺', '槽位', '特别篇', 'regex'],
  },
  {
    id: 'notify_channels',
    label: '推送渠道与企业微信双向 AI',
    tabLabel: '通知与交互',
    section: 'notifications',
    keywords: ['通知', '企微', '企业微信', '菜单', '飞书', 'bark', '推送', 'webhook'],
  },
  {
    id: 'notify_telegram',
    label: 'Telegram 机器人与群组监控',
    tabLabel: '通知与交互',
    section: 'notifications',
    channel: 'telegram',
    keywords: ['telegram', 'tg', '电报', '机器人', '群组', '频道', '捕获'],
  },
  {
    id: 'notify_templates',
    label: '通知模板与夜间免打扰',
    tabLabel: '通知与交互',
    section: 'notifications',
    sub: 'templates',
    keywords: ['模板', '免打扰', '静默', '聚合', 'webpush', '浏览器推送', '追剧更新', '整理入库'],
  },
  {
    id: 'engine_tmdb',
    label: 'TMDB API Key 与元数据设置',
    tabLabel: 'TMDB、搜源与 AI',
    section: 'engines',
    sub: 'tmdb',
    keywords: ['tmdb', 'api', 'key', '语言', '刮削'],
  },
  {
    id: 'engine_ai',
    label: 'AI 识别大模型与看图识片',
    tabLabel: 'TMDB、搜源与 AI',
    section: 'engines',
    sub: 'ai',
    keywords: ['ai', 'llm', 'deepseek', 'openai', 'gemini', '模型', '兜底', '看图'],
  },
  {
    id: 'engine_search',
    label: '资源搜索源连接与探活',
    tabLabel: 'TMDB、搜源与 AI',
    section: 'engines',
    sub: 'search',
    keywords: ['搜索', '聚影', 're0', '盘搜', 'search'],
  },
  {
    id: 'plugins',
    label: '插件管理与精选扩展市场（含观影周报）',
    tabLabel: '插件扩展',
    section: 'plugins',
    keywords: ['插件', 'plugin', '扩展', '自定义', '观影周报', 'emby', 'jellyfin'],
    permission: [PLUGIN_READ, TASK_READ, SYNC_READ],
  },
  {
    id: 'builtin_edge_gateway',
    label: '外部 302 边缘网关 (strmedge)',
    tabLabel: '插件扩展',
    section: 'plugins',
    builtin: 'edge_gateway',
    keywords: ['边缘网关', 'edge', 'strmedge', '节点', '302'],
    permission: TASK_READ,
  },
  {
    id: 'builtin_site_checkin',
    label: '站点每日自动签到（聚影 / RE0 / HDHive）',
    tabLabel: '插件扩展',
    section: 'plugins',
    builtin: 'site_checkin',
    keywords: ['签到', 'hdhive', '聚影', 're0', '自动签到'],
    permission: TASK_READ,
  },
  {
    id: 'builtin_library_health',
    label: '媒体库健康巡检与周报',
    tabLabel: '插件扩展',
    section: 'plugins',
    builtin: 'library_health',
    keywords: ['健康', '巡检', '体检', '周报', '低码率', '无字幕'],
    permission: TASK_READ,
  },
  {
    id: 'builtin_openlist_drive',
    label: 'OpenList 海外与边缘网盘与播放兜底（Pro）',
    tabLabel: '插件扩展',
    section: 'plugins',
    builtin: 'openlist_drive',
    keywords: ['openlist', 'alist', '海外网盘', '边缘网盘', '播放兜底', '回退', 'pro'],
    permission: [SYNC_READ, TASK_READ],
  },
  {
    id: 'sys_license',
    label: '授权与版本（激活 / 离线证书 / 规则词典热更新）',
    tabLabel: '授权、网络与外观',
    section: 'system',
    sub: 'license',
    keywords: ['授权', '版本', '激活', 'license', 'pro', '席位', '离线证书', '规则词典', '热更新'],
  },
  {
    id: 'sys_memory',
    label: '内存与缓存档位',
    tabLabel: '运维与日志',
    section: 'system',
    path: '/logs?tab=cache',
    keywords: ['内存', '缓存', '档位', 'memory', '性能'],
    permission: TASK_READ,
  },
  {
    id: 'sys_network',
    label: '出站网络代理',
    tabLabel: '授权、网络与外观',
    section: 'system',
    sub: 'network',
    keywords: ['代理', 'proxy', 'http', 'socks5', '透明代理', '网络'],
  },
  {
    id: 'sys_appearance',
    label: '登录页壁纸与外观',
    tabLabel: '授权、网络与外观',
    section: 'system',
    sub: 'appearance',
    keywords: ['登录', '背景', '壁纸', '外观', '豆瓣', '模糊'],
  },
  {
    id: 'sys_cache',
    label: '目录缓存与数据库维护',
    tabLabel: '运维与日志',
    section: 'system',
    path: '/logs?tab=cache',
    keywords: ['缓存', 'cache', 'lsdir', '清理', '数据库', '维护', 'vacuum'],
  },
  {
    id: 'sys_diagnostics',
    label: '诊断模式、诊断包与实时写锁',
    tabLabel: '运维与日志',
    section: 'system',
    path: '/logs?tab=diagnostics',
    keywords: ['诊断', 'debug', '日志', '诊断包', 'zip', '排障', '写锁', 'diagnostics'],
    permission: AUDIT_READ,
  },
]

export function filterQuickCommands(query: string, permissions: string[]): QuickCommandEntry[] {
  const visible = QUICK_COMMANDS.filter((item) => hasPermission(item.permission, permissions))
  const q = query.trim().toLowerCase()
  if (!q) return visible
  const tokens = q.split(/\s+/).filter(Boolean)
  return visible.filter((item) => {
    const hay = `${item.label} ${item.desc} ${item.group} ${item.keywords.join(' ')}`.toLowerCase()
    return tokens.every((tok) => hay.includes(tok))
  })
}
