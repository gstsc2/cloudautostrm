<script setup lang="ts">
import { computed, defineAsyncComponent, defineComponent, h, ref, watch, markRaw, type AsyncComponentLoader, type Component } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  Bell,
  FileSearch,
  FolderTree,
  Globe,
  Puzzle,
  Search,
  Settings,
  SlidersHorizontal,
  Sparkles,
  Wand2,
  X,
} from 'lucide-vue-next'
import PageHeader from '@/components/ui/page-header/PageHeader.vue'
import PageFrame from '@/components/ui/page-frame/PageFrame.vue'
import { AUDIT_READ, NOTIFY_READ, PLUGIN_READ, SYNC_READ, TASK_READ } from '@/constants/permissions'
import { hasPermission } from '@/lib/permission'
import { useAuthStore } from '@/stores/auth'

// v2.46.2: 异步设置分片统一包裹加载骨架屏 + 失败重试/版本升级热刷兜底，杜绝弱网或发版切换 Tab 时空白假死
const SettingsChunkLoading = defineComponent({
  name: 'SettingsChunkLoading',
  setup() {
    return () =>
      h('div', { class: 'space-y-4 py-2' }, [
        h('div', { class: 'h-8 w-44 animate-pulse rounded-xl bg-[hsl(var(--muted)/0.75)]' }),
        h('div', { class: 'h-28 w-full animate-pulse rounded-2xl bg-[hsl(var(--muted)/0.65)]' }),
        h('div', { class: 'h-28 w-full animate-pulse rounded-2xl bg-[hsl(var(--muted)/0.55)]' }),
      ])
  },
})

const SettingsChunkError = defineComponent({
  name: 'SettingsChunkError',
  setup() {
    const reload = () => window.location.reload()
    return () =>
      h(
        'div',
        {
          class:
            'flex flex-col items-center justify-center gap-3 rounded-2xl border border-amber-500/30 bg-amber-500/8 px-6 py-10 text-center',
        },
        [
          h('div', { class: 'text-sm font-semibold text-[hsl(var(--foreground))]' }, '当前设置模块加载超时或前端资源已更新'),
          h(
            'div',
            { class: 'max-w-md text-xs text-[hsl(var(--muted-foreground))]' },
            '若后台正在大盘扫盘或刚升级容器版本，请点击下方按钮刷新页面以拉取最新模块资源。',
          ),
          h(
            'button',
            {
              type: 'button',
              onClick: reload,
              class:
                'inline-flex items-center rounded-full bg-[hsl(var(--primary))] px-4 py-1.5 text-xs font-semibold text-[hsl(var(--primary-foreground))] shadow-sm transition hover:opacity-90 cursor-pointer',
            },
            '立即刷新页面',
          ),
        ],
      )
  },
})

function lazySettingsSection(loader: AsyncComponentLoader) {
  return defineAsyncComponent({
    loader,
    loadingComponent: SettingsChunkLoading,
    errorComponent: SettingsChunkError,
    delay: 120,
    timeout: 25000,
    onError(error, retry, fail, attempts) {
      const msg = String((error as Error)?.message || error || '')
      const isChunkMissing =
        msg.includes('Failed to fetch dynamically imported module') ||
        msg.includes('Importing a module script failed') ||
        msg.includes('Loading chunk')
      if (isChunkMissing) {
        const key = 'cas_settings_chunk_reloaded'
        if (typeof window !== 'undefined' && !window.sessionStorage.getItem(key)) {
          window.sessionStorage.setItem(key, '1')
          window.location.reload()
          return
        }
      }
      if (attempts <= 2) {
        retry()
      } else {
        fail()
      }
    },
  })
}

// Batch UX-1: 8 大设置子区块按需懒加载，显著削减设置页首屏 JS chunk 体积
const CategoryRulesSection = lazySettingsSection(
  () => import('@/components/business/monitor/CategoryRulesSection.vue'),
)
const TransferAndRenameSection = lazySettingsSection(
  () => import('@/components/business/settings/system/TransferAndRenameSection.vue'),
)
const Dl302PolicySettingsSection = lazySettingsSection(
  () => import('@/components/business/settings/system/Dl302PolicySettingsSection.vue'),
)
const MediaLibrarySettingsSection = lazySettingsSection(
  () => import('@/components/business/settings/system/MediaLibrarySettingsSection.vue'),
)
const NotifyAndChannelsSection = lazySettingsSection(
  () => import('@/components/business/settings/system/NotifyAndChannelsSection.vue'),
)
const SearchAndAiEnginesSection = lazySettingsSection(
  () => import('@/components/business/settings/system/SearchAndAiEnginesSection.vue'),
)
const PluginsSection = lazySettingsSection(
  () => import('@/components/business/settings/PluginsSection.vue'),
)
const SystemMaintenanceSection = lazySettingsSection(
  () => import('@/components/business/settings/system/SystemMaintenanceSection.vue'),
)

type SettingsTab = {
  key: string
  label: string
  icon: Component
  component: Component
  permission?: string | string[] | null
}

type SearchShortcut = {
  id: string
  label: string
  tabLabel: string
  section: string
  sub?: string
  channel?: string
  path?: string
  keywords: string[]
  permission?: string | string[] | null
}

const TABS: SettingsTab[] = [
  {
    key: 'media_library',
    label: '媒体库与刮削补全',
    icon: markRaw(FileSearch),
    component: markRaw(MediaLibrarySettingsSection),
    permission: TASK_READ,
  },
  {
    key: 'dl302',
    label: '播放与 302',
    icon: markRaw(Globe),
    component: markRaw(Dl302PolicySettingsSection),
    permission: TASK_READ,
  },
  {
    key: 'category_rules',
    label: '分类规则',
    icon: markRaw(FolderTree),
    component: markRaw(CategoryRulesSection),
    permission: TASK_READ,
  },
  {
    key: 'magic_regex',
    label: '识别与命名',
    icon: markRaw(Wand2),
    component: markRaw(TransferAndRenameSection),
    permission: TASK_READ,
  },
  {
    key: 'notifications',
    label: '通知与交互',
    icon: markRaw(Bell),
    component: markRaw(NotifyAndChannelsSection),
    permission: [NOTIFY_READ, TASK_READ],
  },
  {
    key: 'engines',
    label: 'TMDB、搜源与 AI',
    icon: markRaw(Sparkles),
    component: markRaw(SearchAndAiEnginesSection),
    permission: TASK_READ,
  },
  {
    key: 'plugins',
    label: '插件扩展',
    icon: markRaw(Puzzle),
    component: markRaw(PluginsSection),
    permission: PLUGIN_READ,
  },
  {
    key: 'system',
    label: '网络与外观',
    icon: markRaw(SlidersHorizontal),
    component: markRaw(SystemMaintenanceSection),
    permission: TASK_READ,
  },
]

const SEARCH_SHORTCUTS: SearchShortcut[] = [
  {
    id: 'media_library',
    label: 'Emby / Plex / 飞牛 / NFO 刮削补全',
    tabLabel: '媒体库与刮削补全',
    section: 'media_library',
    keywords: ['媒体库', 'emby', 'plex', '飞牛', 'nfo', '刮削', '补全', '海报', '周报', '健康'],
  },
  {
    id: 'dl302',
    label: '302 路由 / 多账号选路 / 播放加速与片头缓存',
    tabLabel: '播放与 302',
    section: 'dl302',
    sub: 'routes',
    keywords: ['302', '直链', '路由', '播放', '负载均衡', 'token', 'dl2', '加速', '片头缓存', 'lru', '预读', 'nginx'],
  },
  {
    id: 'dl302_quark',
    label: '夸克全场景转码 302 防限速策略',
    tabLabel: '播放与 302',
    section: 'dl302',
    sub: 'quark',
    keywords: ['夸克', 'quark', '转码', 'tv', '防限速', '原画', '302'],
  },
  {
    id: 'dl302_cas',
    label: '进阶引擎 · CAS 秒传管理',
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
    label: '资源搜索源与 HDHive 签到',
    tabLabel: 'TMDB、搜源与 AI',
    section: 'engines',
    sub: 'search',
    keywords: ['搜索', '聚影', 're0', 'hdhive', '盘搜', '签到', 'search'],
  },
  {
    id: 'plugins',
    label: '插件管理与自定义扩展',
    tabLabel: '插件扩展',
    section: 'plugins',
    keywords: ['插件', 'plugin', '扩展', '自定义'],
  },
  {
    id: 'sys_network',
    label: '出站网络代理',
    tabLabel: '网络与外观',
    section: 'system',
    sub: 'network',
    keywords: ['代理', 'proxy', 'http', 'socks5', '透明代理', '网络'],
  },
  {
    id: 'sys_appearance',
    label: '登录页壁纸与外观',
    tabLabel: '网络与外观',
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

/** 已迁出设置页的分区：旧书签 /settings?section=xxx 自动跳转到新的唯一入口 */
const MOVED_SECTIONS: Record<string, string> = {
  subreq: '/subscriptions?tab=subreq',
  audit: '/logs?tab=audit',
  security: '/logs?tab=backup',
  cache: '/logs?tab=cache',
  diagnostics: '/logs?tab=diagnostics',
  openlist: '/sync?openlist=1',
}

/** 兼容旧版 12 项 section URL 映射至新版 8 Tab */
const LEGACY_SECTION_MAP: Record<string, { section: string; sub?: string }> = {
  transfer: { section: 'magic_regex' },
  tmdb: { section: 'engines', sub: 'tmdb' },
  ai: { section: 'engines', sub: 'ai' },
  resource_search: { section: 'engines', sub: 'search' },
  outbound_proxy: { section: 'system', sub: 'network' },
  login_background: { section: 'system', sub: 'appearance' },
}

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const visibleTabs = computed(() =>
  TABS.filter((t) => hasPermission(t.permission ?? null, auth.permissions)),
)
const visibleTabKeys = computed(() => new Set(visibleTabs.value.map((t) => t.key)))

const searchQuery = ref('')
const searchOpen = ref(false)

function shortcutPermitted(item: SearchShortcut): boolean {
  if (item.permission !== undefined) {
    return hasPermission(item.permission, auth.permissions)
  }
  if (item.path?.startsWith('/sync')) {
    return hasPermission(SYNC_READ, auth.permissions)
  }
  if (item.path?.startsWith('/logs')) {
    return hasPermission(TASK_READ, auth.permissions)
  }
  return visibleTabKeys.value.has(item.section)
}

function redirectMovedSection(value: unknown, subValue?: unknown): boolean {
  const key = String(value || '')
  const sub = String(subValue ?? route.query.sub ?? '').toLowerCase()
  if (key === 'monitor_tasks') {
    if (sub === 'rules') {
      void router.replace({ path: route.path, query: { section: 'category_rules' } })
      return true
    }
    void router.replace('/organize/directories')
    return true
  }
  if (key === 'system') {
    if (sub === 'cache') {
      void router.replace('/logs?tab=cache')
      return true
    }
    if (sub === 'diagnostics') {
      void router.replace('/logs?tab=diagnostics')
      return true
    }
  }
  const target = MOVED_SECTIONS[key]
  if (!target) return false
  void router.replace(target)
  return true
}

function resolveTabKey(value: unknown): string {
  const key = String(value || '')
  const mapped = LEGACY_SECTION_MAP[key]?.section || key
  if (visibleTabKeys.value.has(mapped)) return mapped
  return visibleTabs.value[0]?.key || ''
}

redirectMovedSection(route.query.section, route.query.sub)
const activeKey = ref(resolveTabKey(route.query.section))

watch(
  visibleTabs,
  (tabs) => {
    if (tabs.length && !tabs.some((t) => t.key === activeKey.value)) {
      activeKey.value = resolveTabKey(route.query.section)
    }
  },
)

function selectTab(key: string) {
  if (!visibleTabKeys.value.has(key)) return
  activeKey.value = key
  void router.replace({
    path: route.path,
    query: { section: key },
  })
}

function jumpToShortcut(item: SearchShortcut) {
  if (!shortcutPermitted(item)) return
  searchQuery.value = ''
  searchOpen.value = false
  if (item.path) {
    void router.push(item.path)
    return
  }
  activeKey.value = item.section
  const query: Record<string, string> = { section: item.section }
  if (item.sub) query.sub = item.sub
  if (item.channel) query.channel = item.channel
  void router.replace({ path: route.path, query })
}

watch(
  () => [route.query.section, route.query.sub],
  ([value, subValue]) => {
    if (redirectMovedSection(value, subValue)) return
    const key = String(value || '')
    if (!key) return
    const mapped = LEGACY_SECTION_MAP[key]?.section || key
    if (visibleTabKeys.value.has(mapped)) {
      activeKey.value = mapped
    }
  },
)

const activeTab = computed(() => visibleTabs.value.find((t) => t.key === activeKey.value) || visibleTabs.value[0] || null)

const visibleShortcuts = computed(() => SEARCH_SHORTCUTS.filter((item) => shortcutPermitted(item)))

const matchedShortcuts = computed(() => {
  const q = searchQuery.value.trim().toLowerCase()
  if (!q) return visibleShortcuts.value.slice(0, 8)
  return visibleShortcuts.value.filter((item) => {
    const hay = `${item.label} ${item.tabLabel} ${item.keywords.join(' ')}`.toLowerCase()
    return hay.includes(q)
  })
})
</script>

<template>
  <div class="flex min-h-full flex-col">
    <PageHeader
      title="系统设置"
      subtitle="集中管理媒体库与刮削补全、播放与 302、分类规则、识别命名、通知交互、TMDB/搜源与 AI、插件扩展与网络外观"
      :icon="Settings"
    />

    <!-- Preset A：MP v2 风格顶部横排 8 Tab + 右侧「搜设置项」直达搜索（悬浮白卡强化视觉层级） -->
    <div class="sticky top-0 z-20 shrink-0 bg-[hsl(var(--background)/0.86)] backdrop-blur-md">
      <div class="mx-auto w-full max-w-[1440px] px-4 pt-3 pb-2 sm:px-6">
        <div class="flex flex-col gap-2 rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-2 shadow-sm lg:flex-row lg:items-center lg:justify-between">
        <!-- 横排 8 Tab（宽屏自适应换行防裁切，移动端横向滚动） -->
        <nav
          class="flex items-center gap-1 overflow-x-auto pb-0.5 lg:flex-wrap lg:overflow-visible lg:pb-0 [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
          aria-label="系统设置分区"
        >
          <button
            v-for="tab in visibleTabs"
            :key="tab.key"
            type="button"
            class="inline-flex shrink-0 items-center gap-1.5 rounded-xl px-2.5 py-1.5 text-[12.5px] font-medium whitespace-nowrap transition-all cursor-pointer xl:px-3 xl:text-[13px]"
            :class="
              activeKey === tab.key
                ? 'mp-gradient-btn text-[hsl(var(--primary-foreground))] font-semibold shadow-sm'
                : 'text-[hsl(var(--foreground)/0.78)] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))]'
            "
            @click="selectTab(tab.key)"
          >
            <component :is="tab.icon" class="h-3.5 w-3.5 shrink-0 xl:h-4 xl:w-4" />
            <span>{{ tab.label }}</span>
          </button>
        </nav>

        <!-- 右侧直达搜索框 -->
        <div class="relative w-full shrink-0 lg:w-44 xl:w-56">
          <Search class="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[hsl(var(--muted-foreground))]" />
          <input
            v-model="searchQuery"
            type="text"
            placeholder="搜设置项（TMDB/企微/代理...）"
            class="h-8.5 w-full rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] pl-8 pr-7 text-xs text-[hsl(var(--foreground))] placeholder:text-[hsl(var(--muted-foreground))] focus:border-[hsl(var(--primary))] focus:outline-none"
            @focus="searchOpen = true"
            @keydown.escape="searchOpen = false"
          />
          <button
            v-if="searchQuery"
            type="button"
            class="absolute right-2 top-1/2 -translate-y-1/2 text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
            @click="searchQuery = ''"
          >
            <X class="h-3.5 w-3.5" />
          </button>

          <div
            v-if="searchOpen"
            class="fixed inset-0 z-20"
            @click="searchOpen = false"
          />
          <div
            v-if="searchOpen"
            class="absolute right-0 top-10 z-30 max-h-80 w-full min-w-[260px] overflow-y-auto rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-1.5 shadow-xl"
          >
            <div v-if="matchedShortcuts.length" class="space-y-0.5">
              <button
                v-for="item in matchedShortcuts"
                :key="item.id"
                type="button"
                class="flex w-full items-center justify-between gap-2 rounded-xl px-2.5 py-2 text-left text-xs transition hover:bg-[hsl(var(--accent))] cursor-pointer"
                @click="jumpToShortcut(item)"
              >
                <span class="truncate font-medium text-[hsl(var(--foreground))]">{{ item.label }}</span>
                <span class="shrink-0 rounded-md bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
                  {{ item.tabLabel }}
                </span>
              </button>
            </div>
            <div v-else class="py-5 text-center text-xs text-[hsl(var(--muted-foreground))]">
              未找到匹配的设置项
            </div>
          </div>
        </div>
        </div>
      </div>
    </div>

    <!-- 100% 全宽设置内容区（统一随 AppLayout <main> 单层滚动，避免移动端双层滚动与顶部挤压） -->
    <div class="min-w-0 flex-1">
      <div class="mx-auto w-full max-w-[1440px] px-4 pt-3 pb-8 sm:px-6">
        <PageFrame>
          <Transition name="page-pane" mode="out-in">
            <component :is="activeTab.component" v-if="activeTab" :key="activeKey" />
            <div v-else class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-8 text-center text-sm text-[hsl(var(--muted-foreground))]">
              当前角色暂无可访问的系统设置分区，请联系管理员分配权限。
            </div>
          </Transition>
        </PageFrame>
      </div>
    </div>
  </div>
</template>
