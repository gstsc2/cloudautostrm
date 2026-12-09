<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch, type Component } from 'vue'
import { useRouter } from 'vue-router'
import {
  Activity,
  Archive,
  Bell,
  BookOpen,
  Bot,
  CalendarClock,
  Clapperboard,
  CopyCheck,
  CornerDownLeft,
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
  X,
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
import { useAuthStore } from '@/stores/auth'

type CommandEntry = {
  id: string
  group: string
  label: string
  desc: string
  to: string
  keywords: string[]
  icon: Component
  permission: string | string[] | null
}

const COMMANDS: CommandEntry[] = [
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
  { id: 'org-directories', group: '整理中心', label: '监控与整理目录', desc: '集中管理自动监控整理目录卡、源路径、入库目标库与后处理', to: '/organize/directories', keywords: ['监控', '目录监控', '整理目录', '整理任务', '监控目录'], icon: Radar, permission: TASK_READ },

  // 网盘存储与 STRM
  { id: 'drives', group: '网盘存储', label: '网盘账号管理', desc: '115 / 夸克 / UC / 阿里云 / 天翼 / 移动 / 123 / 光鸭账号、扫码与缓存路径', to: '/drives', keywords: ['网盘', '账号', '115', '夸克', 'uc', '天翼', '移动', '阿里', '扫码', 'cookie', 'drives'], icon: HardDrive, permission: DRIVE_ACCOUNT_READ },
  { id: 'dl302-strm', group: '网盘存储', label: 'STRM 同步与运维', desc: '全量/增量/断点续扫 STRM 同步、各网盘目录缓存状态与删源即时联动', to: '/drives/strm', keywords: ['strm', '生成', '同步', '缓存', '80t', '断点', '删源'], icon: FileCode2, permission: TASK_READ },
  { id: 'sync', group: '网盘存储', label: '跨盘 / 本地同步', desc: '配置云盘间互传、本地目录上传下载同步任务', to: '/sync', keywords: ['同步', '跨盘', '本地同步', '搬运', 'sync'], icon: RefreshCw, permission: SYNC_READ },

  // 运维与日志
  { id: 'ops-logs', group: '运维与日志', label: '运行日志中心', desc: '按模块（网盘/追剧/整理/通知）排查实时任务与失败原因', to: '/logs?tab=logs', keywords: ['日志', '运行日志', '报错', '排错', 'logs'], icon: ScrollText, permission: TASK_READ },
  { id: 'dl302-analytics', group: '运维与日志', label: '播放记录与质量分析', desc: '查看 302 命中率、播放会话明细与夸克播放质量遥测', to: '/logs?tab=playback', keywords: ['播放记录', '播放统计', '播放日志', '播放质量', '遥测', 'analytics'], icon: PlayCircle, permission: TASK_READ },
  { id: 'ops-calendar', group: '运维与日志', label: '调度管理与 24h 日历', desc: '一键暂停/恢复全部后台自动调度，查看未来 24 小时定时任务分布与冲突告警', to: '/logs?tab=scheduler', keywords: ['调度', '日历', '定时', '错峰', '暂停调度', 'cron', 'scheduler', 'quota'], icon: CalendarClock, permission: TASK_READ },
  { id: 'ops-probes', group: '运维与日志', label: '系统健康探针与自检', desc: '检查数据库、302 播放引擎、网盘、TMDB、AI 与媒体库连通状态', to: '/logs?tab=probes', keywords: ['探针', '健康检查', '自检', 'probes', 'health'], icon: Activity, permission: TASK_READ },
  { id: 'ops-diagnostics', group: '运维与日志', label: '诊断模式、一键诊断包与实时写锁', desc: '开启 DEBUG 诊断日志镜像、查看实时写入协调锁并下载脱敏诊断包 ZIP', to: '/logs?tab=diagnostics', keywords: ['诊断', 'debug', '日志', '诊断包', 'zip', '排障', '写锁', 'diagnostics'], icon: Activity, permission: AUDIT_READ },
  { id: 'ops-backup', group: '运维与日志', label: '一键备份恢复与配置导入导出', desc: '创建 SQLite 备份快照、导出声明式配置与会话管理', to: '/logs?tab=backup', keywords: ['备份', '恢复', '导出', '快照', 'backup'], icon: Archive, permission: AUDIT_READ },
  { id: 'ops-cache', group: '运维与日志', label: '缓存与数据库维护', desc: '管理代理图片/分享/TMDB 缓存与 SQLite 数据库维护', to: '/logs?tab=cache', keywords: ['缓存', 'cache', 'lsdir', '清理', '数据库', '维护'], icon: Database, permission: TASK_READ },
  { id: 'ops-audit', group: '运维与日志', label: '系统审计日志', desc: '追溯用户登录、配置修改与高危操作记录', to: '/logs?tab=audit', keywords: ['审计', 'audit', '操作记录'], icon: ShieldCheck, permission: AUDIT_READ },

  // 系统设置（按使用频率排序）
  { id: 'media-scrape', group: '系统设置', label: '设置 · 媒体库与刮削补全（NFO / 健康周报 / 去重 / 蓝光原盘）', desc: '本地 STRM 刮削 NFO 海报、库健康巡检、网盘重复去重、蓝光原盘归集与 Emby 刷库', to: '/settings?section=media_library', keywords: ['刮削', '补全', 'nfo', '海报', 'emby', 'plex', '飞牛', '媒体库', '健康周报'], icon: FileSearch, permission: TASK_READ },
  { id: 'media-dedup', group: '系统设置', label: '设置 · 网盘媒体库重复去重（同哈希/同体积 + 同步清 STRM）', desc: '精准筛查网盘同哈希同体积重复影片，移入回收站并 0 秒同步删除 .strm 与空目录', to: '/settings?section=media_library&sub=dedup', keywords: ['去重', '重复', '哈希', 'hash', 'dedup', '清理重复', '释放空间'], icon: CopyCheck, permission: TASK_READ },
  { id: 'media-bluray', group: '系统设置', label: '设置 · 蓝光原盘自动识别与一键归集（BDMV / .iso）', desc: '识别混在普通电影目录的 BDMV 文件夹与 .iso 原盘，一键整目录迁移至蓝光原盘目录', to: '/settings?section=media_library&sub=bluray', keywords: ['蓝光', '原盘', 'bdmv', 'iso', 'bluray', '归集', '迁移'], icon: Disc3, permission: TASK_READ },
  { id: 'dl302-config', group: '系统设置', label: '设置 · 播放与 302 策略（夸克三模式 / CAS / 反代）', desc: '夸克全场景转码 302 / 仅外网 / 原画下载预设、多账号负载均衡与进阶引擎', to: '/settings?section=dl302', keywords: ['302', '直链', '夸克', '加速', '负载均衡', 'token', '播放', 'cas', '反代'], icon: Globe, permission: TASK_READ },
  { id: 'set-category-rules', group: '系统设置', label: '设置 · 分类规则（电影 / 剧集二级分流）', desc: '按 TMDB 类型、语种与产地配置自动分流子目录规则', to: '/settings?section=category_rules', keywords: ['分类规则', '二级分类', '电影', '剧集', '综艺', '动画', 'category'], icon: FolderTree, permission: TASK_READ },
  { id: 'set-regex', group: '系统设置', label: '设置 · 识别与命名中心（纠正词 / 命名风格 / 分版）', desc: '可视化管理片名纠正词表、全站输出命名风格、多套自定义模板与综艺特别篇策略', to: '/settings?section=magic_regex', keywords: ['正则', '魔法规则', 'regex', '重命名规则', '命名', '识别测试', '纠正词', '自定义模板'], icon: Wand2, permission: TASK_READ },
  { id: 'set-tmdb', group: '系统设置', label: '设置 · TMDB 刮削接口', desc: '配置 TMDB API Key 与默认刮削语言', to: '/settings?section=engines&sub=tmdb', keywords: ['tmdb', 'api key', '模板', '刮削key'], icon: Clapperboard, permission: TASK_READ },
  { id: 'set-ai', group: '系统设置', label: '设置 · AI 模型配置（OpenCode / OpenAI）', desc: '配置整理兜底、AI 看图识片与 AI 智能体模型', to: '/settings?section=engines&sub=ai', keywords: ['ai', 'llm', 'opencode', 'deepseek', 'openai', '模型', '看图'], icon: Bot, permission: TASK_READ },
  { id: 'set-notify', group: '系统设置', label: '设置 · 通知渠道与企微应用', desc: '企业微信应用（推送+双向AI+自定义菜单）、TG/飞书/Bark 等通知', to: '/settings?section=notifications', keywords: ['通知', '企微', '企业微信', '菜单', '飞书', 'bark', '推送'], icon: Bell, permission: [NOTIFY_READ, TASK_READ] },
  { id: 'set-search', group: '系统设置', label: '设置 · 资源搜索与 HDHive', desc: '配置聚影、RE0、盘搜等网盘资源搜索接口与 HDHive 账号签到', to: '/settings?section=engines&sub=search', keywords: ['资源搜索', '聚影', 're0', 'hdhive', '盘搜', '签到'], icon: Search, permission: TASK_READ },
  { id: 'set-proxy', group: '系统设置', label: '设置 · 出站网络代理', desc: '统一管理 TMDB、Telegram、AI、通知的出站代理', to: '/settings?section=system&sub=network', keywords: ['代理', '出站代理', 'proxy', 'socks5', '科学', '网络'], icon: Network, permission: TASK_READ },
  { id: 'sync-openlist', group: '网盘同步', label: '跨盘同步 · OpenList 地址配置', desc: '在跨盘/本地同步页配置 OpenList 服务地址与 Token', to: '/sync?openlist=1', keywords: ['openlist', 'alist', '挂载', '跨盘同步'], icon: Network, permission: SYNC_READ },
  { id: 'set-plugins', group: '系统设置', label: '设置 · 插件管理', desc: '查看、启停或上传自定义扩展插件', to: '/settings?section=plugins', keywords: ['插件', 'plugin', '扩展'], icon: Puzzle, permission: PLUGIN_READ },
  { id: 'set-login-bg', group: '系统设置', label: '设置 · 登录页外观', desc: '自定义登录页豆瓣剧照背景、模糊度与轮播', to: '/settings?section=system&sub=appearance', keywords: ['登录页', '背景', '外观', '壁纸'], icon: ImageIcon, permission: TASK_READ },
  { id: 'users', group: '系统设置', label: '用户与 RBAC 权限管理', desc: '管理多用户账号、角色与细粒度权限', to: '/users', keywords: ['用户', '权限', 'rbac', '角色', 'users'], icon: Users, permission: USER_READ },
  { id: 'docs', group: '帮助', label: '说明文档与使用手册', desc: '查看正则、TMDB、302、CAS、网盘路径与 AI 助手完整文档', to: '/docs', keywords: ['文档', '帮助', '说明', '教程', 'docs'], icon: BookOpen, permission: null },
]

const router = useRouter()
const authStore = useAuthStore()

const open = ref(false)
const query = ref('')
const activeIndex = ref(0)
const inputRef = ref<HTMLInputElement | null>(null)

const visibleCommands = computed(() =>
  COMMANDS.filter((item) => hasPermission(item.permission, authStore.permissions)),
)

const filteredCommands = computed(() => {
  const q = query.value.trim().toLowerCase()
  if (!q) return visibleCommands.value
  const tokens = q.split(/\s+/).filter(Boolean)
  return visibleCommands.value.filter((item) => {
    const hay = `${item.label} ${item.desc} ${item.group} ${item.keywords.join(' ')}`.toLowerCase()
    return tokens.every((tok) => hay.includes(tok))
  })
})

const groupedCommands = computed(() => {
  const groups: Array<{ name: string; items: Array<{ item: CommandEntry; flatIndex: number }> }> = []
  const map = new Map<string, Array<{ item: CommandEntry; flatIndex: number }>>()
  filteredCommands.value.forEach((item, flatIndex) => {
    let arr = map.get(item.group)
    if (!arr) {
      arr = []
      map.set(item.group, arr)
      groups.push({ name: item.group, items: arr })
    }
    arr.push({ item, flatIndex })
  })
  return groups
})

watch(filteredCommands, () => {
  activeIndex.value = 0
})

function openPalette() {
  open.value = true
  query.value = ''
  activeIndex.value = 0
  // Desktop auto-focuses for instant keyboard navigation; mobile avoids forced keyboard/zoom jump
  if (typeof window !== 'undefined' && window.innerWidth >= 640) {
    nextTick(() => inputRef.value?.focus())
  }
}

function closePalette() {
  open.value = false
}

function selectCommand(item: CommandEntry) {
  closePalette()
  void router.push(item.to)
}

function searchDiscoverFallback() {
  const q = query.value.trim()
  closePalette()
  if (q) {
    void router.push({ path: '/discover', query: { q } })
  } else {
    void router.push('/discover')
  }
}

function handlePaletteKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape') {
    e.preventDefault()
    closePalette()
    return
  }
  const total = filteredCommands.value.length
  if (e.key === 'ArrowDown') {
    e.preventDefault()
    if (total > 0) activeIndex.value = (activeIndex.value + 1) % total
  } else if (e.key === 'ArrowUp') {
    e.preventDefault()
    if (total > 0) activeIndex.value = (activeIndex.value - 1 + total) % total
  } else if (e.key === 'Enter') {
    e.preventDefault()
    const picked = filteredCommands.value[activeIndex.value]
    if (picked) selectCommand(picked)
    else if (query.value.trim()) searchDiscoverFallback()
  }
}

function handleGlobalKeydown(e: KeyboardEvent) {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
    e.preventDefault()
    if (open.value) closePalette()
    else openPalette()
  }
}

function handleCustomOpen() {
  openPalette()
}

onMounted(() => {
  window.addEventListener('keydown', handleGlobalKeydown)
  window.addEventListener('cloudautostrm:open-command-palette', handleCustomOpen)
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', handleGlobalKeydown)
  window.removeEventListener('cloudautostrm:open-command-palette', handleCustomOpen)
})
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open"
      class="fixed inset-0 z-[90] flex items-start justify-center bg-black/55 px-3 pt-[max(1rem,env(safe-area-inset-top))] backdrop-blur-xs sm:px-4 sm:pt-[10vh]"
      @click.self="closePalette"
    >
      <div
        class="glass-dock-sheet w-full max-w-[92vw] overflow-hidden rounded-[20px] sm:max-w-xl sm:rounded-[22px]"
        @keydown="handlePaletteKeydown"
      >
        <!-- Search bar -->
        <div class="flex items-center gap-2 border-b border-[hsl(var(--border))] px-3.5 py-2.5 sm:gap-2.5 sm:px-4 sm:py-3">
          <Search class="h-4 w-4 shrink-0 text-[hsl(var(--primary))]" />
          <input
            ref="inputRef"
            v-model="query"
            type="text"
            inputmode="search"
            enterkeyhint="go"
            placeholder="搜功能、设置或影视（如：刮削、夸克、企微）"
            class="min-w-0 flex-1 bg-transparent text-[16px] leading-snug text-[hsl(var(--foreground))] placeholder:text-[hsl(var(--muted-foreground))] focus:outline-none sm:text-sm"
          />
          <button
            v-if="query"
            type="button"
            class="rounded-full p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] cursor-pointer"
            aria-label="清空搜索"
            @click="query = ''"
          >
            <X class="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            class="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-[hsl(var(--foreground)/0.08)] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] sm:hidden"
            aria-label="关闭快捷搜索"
            @click="closePalette"
          >
            <X class="h-4 w-4" />
          </button>
          <kbd class="hidden rounded border border-[hsl(var(--border))] bg-[hsl(var(--muted))] px-1.5 py-0.5 font-mono text-[10px] text-[hsl(var(--muted-foreground))] sm:inline">
            ESC
          </kbd>
        </div>

        <!-- Results -->
        <div class="max-h-[46dvh] overflow-y-auto overscroll-contain p-1.5 space-y-2 sm:max-h-[58vh] sm:p-2 sm:space-y-2.5">
          <template v-if="groupedCommands.length">
            <div v-for="grp in groupedCommands" :key="grp.name" class="space-y-0.5">
              <div class="px-2.5 py-0.5 text-[10.5px] font-semibold tracking-wider text-[hsl(var(--muted-foreground))] sm:py-1">
                {{ grp.name }}
              </div>
              <button
                v-for="{ item, flatIndex } in grp.items"
                :key="item.id"
                type="button"
                class="flex w-full items-center gap-2.5 rounded-xl px-2.5 py-1.5 text-left transition-colors cursor-pointer sm:gap-3 sm:px-3 sm:py-2"
                :class="
                  flatIndex === activeIndex
                    ? 'bg-[hsl(var(--primary)/0.14)] text-[hsl(var(--foreground))]'
                    : 'text-[hsl(var(--foreground)/0.88)] hover:bg-[hsl(var(--accent)/0.7)]'
                "
                @mouseenter="activeIndex = flatIndex"
                @click="selectCommand(item)"
              >
                <span
                  class="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg border sm:h-8 sm:w-8"
                  :class="
                    flatIndex === activeIndex
                      ? 'border-[hsl(var(--primary)/0.4)] bg-[hsl(var(--primary)/0.15)] text-[hsl(var(--primary))]'
                      : 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.45)] text-[hsl(var(--muted-foreground))]'
                  "
                >
                  <component :is="item.icon" class="h-3.5 w-3.5 sm:h-4 sm:w-4" />
                </span>
                <div class="min-w-0 flex-1">
                  <div class="truncate text-xs font-medium">{{ item.label }}</div>
                  <div class="truncate text-[11px] text-[hsl(var(--muted-foreground))]">{{ item.desc }}</div>
                </div>
                <CornerDownLeft
                  v-if="flatIndex === activeIndex"
                  class="hidden h-3.5 w-3.5 shrink-0 text-[hsl(var(--primary))] sm:inline"
                />
              </button>
            </div>
          </template>

          <div v-else class="px-4 py-6 text-center space-y-3 sm:py-8">
            <div class="text-xs text-[hsl(var(--muted-foreground))]">
              未找到匹配「{{ query }}」的功能入口
            </div>
            <button
              type="button"
              class="inline-flex items-center gap-1.5 rounded-lg border border-[hsl(var(--primary)/0.4)] bg-[hsl(var(--primary)/0.1)] px-3 py-1.5 text-xs font-medium text-[hsl(var(--primary))] hover:bg-[hsl(var(--primary)/0.18)] cursor-pointer"
              @click="searchDiscoverFallback"
            >
              <Search class="h-3.5 w-3.5" />
              在「影视发现」中搜索「{{ query }}」
            </button>
          </div>
        </div>

        <!-- Footer hint (desktop keyboard hints; mobile stays compact) -->
        <div class="hidden flex-wrap items-center justify-between gap-2 border-t border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] px-4 py-2 text-[11px] text-[hsl(var(--muted-foreground))] sm:flex">
          <div class="flex items-center gap-3">
            <span><kbd class="font-mono">↑↓</kbd> 切换</span>
            <span><kbd class="font-mono">Enter</kbd> 直达</span>
            <span><kbd class="font-mono">Ctrl+K</kbd> 随时呼出</span>
          </div>
          <span>共 {{ filteredCommands.length }} 项直达入口</span>
        </div>
      </div>
    </div>
  </Teleport>
</template>
