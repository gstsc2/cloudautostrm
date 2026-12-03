<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch, type Component } from 'vue'
import { useRouter } from 'vue-router'
import {
  Activity,
  Archive,
  ArrowLeftRight,
  Bell,
  BookOpen,
  Bot,
  CalendarClock,
  Clapperboard,
  CornerDownLeft,
  Database,
  FileCode2,
  FileSearch,
  Film,
  FolderSync,
  FolderTree,
  Gauge,
  Globe,
  HardDrive,
  Home,
  Image as ImageIcon,
  LayoutGrid,
  ListChecks,
  Network,
  PlayCircle,
  Puzzle,
  Radar,
  Radio,
  RefreshCw,
  Rss,
  ScanSearch,
  ScrollText,
  Search,
  Server,
  ShieldCheck,
  Sparkles,
  Users,
  Wand2,
  Workflow,
  X,
} from 'lucide-vue-next'
import { DRIVE_ACCOUNT_READ, SYNC_READ, TASK_READ, USER_READ } from '@/constants/permissions'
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
  permission: string | null
}

const COMMANDS: CommandEntry[] = [
  // 核心工作台 & 追剧
  { id: 'home', group: '常用入口', label: '首页工作台', desc: '海报墙、运行 KPI、网盘容量与今日播出日历', to: '/', keywords: ['首页', 'home', '大盘', '海报'], icon: Home, permission: null },
  { id: 'tasks', group: '追剧与发现', label: '追剧任务与 115 磁力离线', desc: '管理分享链接转存、追更任务、115 磁力离线与广告过滤订阅', to: '/tasks', keywords: ['追剧', '任务', '转存', '分享', '离线', '115', '磁力', '广告过滤', 'tasks'], icon: Film, permission: TASK_READ },
  { id: 'discover', group: '追剧与发现', label: '影视发现', desc: '搜索 TMDB / 豆瓣热门影视并一键建追剧任务', to: '/discover', keywords: ['发现', '搜片', '热门', '电影', '电视剧', 'discover'], icon: Search, permission: TASK_READ },
  { id: 'subscriptions', group: '追剧与发现', label: '订阅中心', desc: '豆瓣 / 关键词 / RSS / TMDB 榜单 / MoviePilot / 求片审批', to: '/tools/subscriptions-hub', keywords: ['订阅', '豆瓣', 'rss', '关键词', 'moviepilot', '求片', '榜单'], icon: Rss, permission: TASK_READ },
  { id: 'telegram', group: '追剧与发现', label: 'Telegram 监控与机器人', desc: '配置 TG 机器人、个人号 MTProto 频道监听与捕获记录', to: '/telegram', keywords: ['telegram', 'tg', '机器人', '频道', 'mtproto', '监控'], icon: Radio, permission: TASK_READ },
  { id: 'agent', group: '常用入口', label: 'AI 智能体助手（全屏）', desc: '自然语言运维排查、追剧整理与审批执行', to: '/agent', keywords: ['ai', 'agent', '助手', '智能体', '对话'], icon: Bot, permission: TASK_READ },

  // 监控整理 & 媒体库
  { id: 'org-tasks', group: '整理与媒体库', label: '监控整理 · 整理任务', desc: '配置自动整理规则、综艺槽位与加更版 Season 00 策略', to: '/tasks/monitor-organize?tab=tasks', keywords: ['整理', '整理任务', '综艺', '加更', 'season00', '槽位', 'organize'], icon: ListChecks, permission: TASK_READ },
  { id: 'org-sources', group: '整理与媒体库', label: '监控整理 · 监控源', desc: '管理云盘/本地/离线待整理监控目录', to: '/tasks/monitor-organize?tab=sources', keywords: ['监控源', '待整理', '扫描目录', 'sources'], icon: Radar, permission: TASK_READ },
  { id: 'org-repair', group: '整理与媒体库', label: '库内重整（重命名 / 移动 / 重刮削）', desc: '指定文件夹三开关自由组合重整、自定义移动与定向重刮削', to: '/tasks/monitor-organize?tab=repair', keywords: ['重整', '库内重整', '重命名', '移动', '指定文件夹', '重刮削', 'repair'], icon: FolderSync, permission: TASK_READ },
  { id: 'org-variety', group: '整理与媒体库', label: '存量综艺一键重编号', desc: 'Emby 槽位重编与加更版归入 Season 00 / 排除', to: '/tasks/monitor-organize?tab=repair&sub=variety', keywords: ['综艺重编', '重编号', '槽位', '加更版', 'season 00', 'renumber'], icon: Sparkles, permission: TASK_READ },
  { id: 'org-board', group: '整理与媒体库', label: '整理看板', desc: '按作品/季查看整理计划并批量人工纠正', to: '/tasks/monitor-organize?tab=board', keywords: ['看板', '待确认', '纠正', 'board'], icon: LayoutGrid, permission: TASK_READ },
  { id: 'org-rules', group: '整理与媒体库', label: '分类规则', desc: '自定义电影/剧集二级分类目录匹配规则', to: '/tasks/monitor-organize?tab=rules', keywords: ['分类', '规则', '二级分类', 'rules'], icon: FolderTree, permission: TASK_READ },
  { id: 'org-redundant', group: '整理与媒体库', label: '整理冗余区', desc: '查看和清理重复/洗版移入的冗余文件', to: '/tasks/monitor-organize?tab=redundant', keywords: ['冗余', '重复', '洗版', 'redundant'], icon: Archive, permission: TASK_READ },
  { id: 'org-identify', group: '整理与媒体库', label: '文件名识别测试', desc: '输入任意文件名测试三阶识别与 TMDB 匹配效果', to: '/tasks/monitor-organize?tab=identify', keywords: ['识别', '测试', '文件名', 'identify'], icon: ScanSearch, permission: TASK_READ },
  { id: 'media-scrape', group: '整理与媒体库', label: '媒体库 · NFO 刮削', desc: '扫描本地 STRM 补全或覆盖 NFO 与海报/背景图', to: '/tools/media-targets?tab=scrape', keywords: ['刮削', 'nfo', '海报', 'strm刮削', 'scrape'], icon: FileSearch, permission: TASK_READ },
  { id: 'media-health', group: '整理与媒体库', label: '媒体库 · 库健康周报', desc: '巡检缺 NFO/缺海报/缺 MediaInfo 与 Emby 对账', to: '/tools/media-targets?tab=health', keywords: ['健康', '周报', 'mediainfo', '对账', 'health'], icon: Activity, permission: TASK_READ },
  { id: 'media-targets', group: '整理与媒体库', label: '媒体库 · Emby / Plex / 飞牛目标', desc: '配置外部媒体库连接与自动刷库', to: '/tools/media-targets?tab=targets', keywords: ['emby', 'plex', '飞牛', '媒体库', '刷库', 'targets'], icon: Database, permission: TASK_READ },
  { id: 'workflows', group: '整理与媒体库', label: '工作流编排', desc: '可视化串联追剧、整理、STRM、刮削、刷库与通知', to: '/workflows', keywords: ['工作流', '编排', '自动化', 'workflow'], icon: Workflow, permission: TASK_READ },

  // 播放与 302
  { id: 'dl302-strm', group: '播放与 302', label: 'STRM 生成与同步运维', desc: '全量/增量/80T 异步断点同步 STRM 与目录差异预览', to: '/dl302?tab=strm', keywords: ['strm', '生成', '同步', '预览', '80t', '断点'], icon: FileCode2, permission: null },
  { id: 'dl302-config', group: '播放与 302', label: '302 直链设置与夸克/多账号加速', desc: '夸克 TV 真 302、Range 分级代理、多账号负载均衡与 Token 鉴权', to: '/dl302?tab=dl302', keywords: ['302', '直链', '夸克', '加速', '负载均衡', 'token', '播放'], icon: Globe, permission: null },
  { id: 'dl302-analytics', group: '播放与 302', label: '播放分析（统计 / 日志 / 质量）', desc: '查看 302 命中率、播放会话明细与夸克播放质量遥测', to: '/dl302?tab=analytics', keywords: ['播放统计', '播放日志', '播放质量', '遥测', 'analytics'], icon: PlayCircle, permission: null },
  { id: 'dl302-cas', group: '播放与 302', label: '进阶 · CAS 秒传与旧版迁移', desc: 'CAS 索引管理、移动 139 秒传与旧版 CASX .cas 迁移', to: '/dl302?tab=advanced&sub=cas', keywords: ['cas', '秒传', 'casx', '139', '迁移'], icon: Database, permission: null },
  { id: 'dl302-proxy', group: '播放与 302', label: '进阶 · 播放器反代设置', desc: '配置可选 Emby/Jellyfin 透明反代端口（如 8097）', to: '/dl302?tab=advanced&sub=proxy', keywords: ['反代', '8097', 'emby反代', 'proxy'], icon: Server, permission: null },

  // 网盘存储
  { id: 'drives', group: '网盘存储', label: '网盘账号管理', desc: '115 / 夸克 / UC / 阿里云 / 天翼 / 移动 / 123 / 光鸭账号、扫码与缓存路径', to: '/drives', keywords: ['网盘', '账号', '115', '夸克', 'uc', '天翼', '移动', '阿里', '扫码', 'cookie', 'drives'], icon: HardDrive, permission: DRIVE_ACCOUNT_READ },
  { id: 'sync', group: '网盘存储', label: '跨盘 / 本地同步', desc: '配置云盘间互传、本地目录上传下载同步任务', to: '/sync', keywords: ['同步', '跨盘', '本地同步', '搬运', 'sync'], icon: RefreshCw, permission: SYNC_READ },

  // 运维与日志
  { id: 'ops-logs', group: '运维与日志', label: '运行日志中心', desc: '按模块（网盘/追剧/整理/通知）排查实时任务与失败原因', to: '/logs?tab=logs', keywords: ['日志', '运行日志', '报错', '排错', 'logs'], icon: ScrollText, permission: TASK_READ },
  { id: 'ops-calendar', group: '运维与日志', label: '调度日历与错峰视图', desc: '查看未来 24 小时全部定时任务触发密度与冲突告警', to: '/logs?tab=calendar', keywords: ['调度', '日历', '定时', '错峰', 'cron', 'scheduler'], icon: CalendarClock, permission: TASK_READ },
  { id: 'ops-quota', group: '运维与日志', label: '全局调度暂停与配额限流', desc: '一键暂停全局调度与调整并发配额上限', to: '/logs?tab=quota', keywords: ['配额', '限流', '暂停调度', 'quota'], icon: Gauge, permission: TASK_READ },
  { id: 'ops-probes', group: '运维与日志', label: '系统健康探针与自检', desc: '检查数据库、dl302、网盘、TMDB、AI 与媒体库连通状态', to: '/logs?tab=probes', keywords: ['探针', '健康检查', '自检', 'probes', 'health'], icon: Activity, permission: TASK_READ },
  { id: 'ops-backup', group: '运维与日志', label: '一键备份恢复与配置导入导出', desc: '创建 SQLite 备份快照、导出声明式配置与会话管理', to: '/logs?tab=backup', keywords: ['备份', '恢复', '导出', '快照', 'backup'], icon: Archive, permission: TASK_READ },
  { id: 'ops-audit', group: '运维与日志', label: '系统审计日志', desc: '追溯用户登录、配置修改与高危操作记录', to: '/logs?tab=audit', keywords: ['审计', 'audit', '操作记录'], icon: ShieldCheck, permission: TASK_READ },

  // 系统设置
  { id: 'set-tmdb', group: '系统设置', label: '设置 · TMDB 与重命名模板', desc: '配置 TMDB API Key、语言与电影/剧集默认命名模板', to: '/settings?section=tmdb', keywords: ['tmdb', 'api key', '模板', '刮削key'], icon: Clapperboard, permission: null },
  { id: 'set-ai', group: '系统设置', label: '设置 · AI 模型配置（OpenCode / OpenAI）', desc: '配置整理兜底与 AI 智能体模型、预设与连通性测试', to: '/settings?section=ai', keywords: ['ai', 'llm', 'opencode', 'deepseek', 'openai', '模型'], icon: Bot, permission: null },
  { id: 'set-regex', group: '系统设置', label: '设置 · 重命名魔法正则规则', desc: '管理自定义正则与内置魔法重命名规则（已并入转存与命名规则）', to: '/settings?section=transfer&sub=regex', keywords: ['正则', '魔法规则', 'regex', '重命名规则'], icon: Wand2, permission: null },
  { id: 'set-transfer', group: '系统设置', label: '设置 · 转存与命名规则', desc: '全局转存文件大小、后缀防覆盖偏好与重命名正则', to: '/settings?section=transfer', keywords: ['转存', '后缀', '过滤', 'transfer'], icon: ArrowLeftRight, permission: null },
  { id: 'set-notify', group: '系统设置', label: '设置 · 通知渠道与企微应用', desc: '企业微信应用（推送+双向AI+自定义菜单）、TG/飞书/Bark 等通知', to: '/settings?section=notifications', keywords: ['通知', '企微', '企业微信', '菜单', '飞书', 'bark', '推送'], icon: Bell, permission: null },
  { id: 'set-search', group: '系统设置', label: '设置 · 资源搜索与 HDHive', desc: '配置聚影、RE0、盘搜等网盘资源搜索接口与 HDHive 账号签到', to: '/settings?section=resource_search', keywords: ['资源搜索', '聚影', 're0', 'hdhive', '盘搜', '签到'], icon: Search, permission: null },
  { id: 'set-hdhive', group: '系统设置', label: '设置 · HDHive / RE0 多账号签到', desc: '管理 HDHive / re0.me 账号凭据、自动签到与解锁积分上限', to: '/settings?section=resource_search&sub=hdhive', keywords: ['hdhive', 're0', '账号', '签到', '积分'], icon: Search, permission: null },
  { id: 'set-proxy', group: '系统设置', label: '设置 · 网络与连接（出站代理）', desc: '统一管理 TMDB、Telegram、AI 与通知的出站代理规则', to: '/settings?section=outbound_proxy', keywords: ['代理', '出站代理', 'proxy', 'socks5', '科学', '网络'], icon: Network, permission: null },
  { id: 'set-openlist', group: '系统设置', label: '设置 · 网络与连接（OpenList 对接）', desc: '配置 OpenList / AList 服务联动（已并入网络与连接）', to: '/settings?section=outbound_proxy&sub=openlist', keywords: ['openlist', 'alist'], icon: FolderTree, permission: null },
  { id: 'set-plugins', group: '系统设置', label: '设置 · 插件管理', desc: '查看、启停或上传自定义扩展插件', to: '/settings?section=plugins', keywords: ['插件', 'plugin', '扩展'], icon: Puzzle, permission: null },
  { id: 'set-cache', group: '系统设置', label: '设置 · 缓存与数据库维护', desc: '管理代理图片/分享/TMDB 缓存与 SQLite 数据库维护', to: '/settings?section=cache', keywords: ['缓存', 'cache', 'lsdir', '清理', '数据库', '维护'], icon: Database, permission: null },
  { id: 'set-security', group: '运维与日志', label: '安全凭据健康与备份快照', desc: '检查凭据加密健康、一键备份与活跃会话（已统一归入运维中心）', to: '/logs?tab=backup', keywords: ['安全', '密码', '凭据', 'security', '备份'], icon: ShieldCheck, permission: null },
  { id: 'set-login-bg', group: '系统设置', label: '设置 · 登录页外观', desc: '自定义登录页豆瓣剧照背景、模糊度与轮播', to: '/settings?section=login_background', keywords: ['登录页', '背景', '外观', '壁纸'], icon: ImageIcon, permission: null },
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
