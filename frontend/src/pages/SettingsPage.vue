<script setup lang="ts">
import { computed, defineAsyncComponent, defineComponent, h, onBeforeUnmount, onMounted, ref, watch, markRaw, type AsyncComponentLoader, type Component } from 'vue'
import { onBeforeRouteLeave, onBeforeRouteUpdate, useRoute, useRouter } from 'vue-router'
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
import { NOTIFY_READ, PLUGIN_READ, SYNC_READ, TASK_READ } from '@/constants/permissions'
import { SETTINGS_SEARCH_SHORTCUTS, type SettingsSearchShortcut } from '@/constants/quickCommands'
import { hasPermission } from '@/lib/permission'
import { useAuthStore } from '@/stores/auth'
import { useSettingsDirtyGuard } from '@/composables/useSettingsDirtyGuard'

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

type SearchShortcut = SettingsSearchShortcut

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
    permission: [PLUGIN_READ, TASK_READ, SYNC_READ],
  },
  {
    key: 'system',
    label: '授权、网络与外观',
    icon: markRaw(SlidersHorizontal),
    component: markRaw(SystemMaintenanceSection),
    permission: TASK_READ,
  },
]

const SEARCH_SHORTCUTS: SearchShortcut[] = SETTINGS_SEARCH_SHORTCUTS

/** 已迁出设置页的分区：旧书签 /settings?section=xxx 自动跳转到新的唯一入口 */
const MOVED_SECTIONS: Record<string, string> = {
  subreq: '/subscriptions?tab=subreq',
  audit: '/logs?tab=audit',
  security: '/logs?tab=backup',
  cache: '/logs?tab=cache',
  diagnostics: '/logs?tab=diagnostics',
  edge_gateway: '/settings?section=plugins&builtin=edge_gateway',
  openlist: '/sync?openlist=1',
  library_health: '/settings?section=plugins&builtin=library_health',
}

/** 兼容旧版 12 项 section URL 映射至新版 8 Tab */
const LEGACY_SECTION_MAP: Record<string, { section: string; sub?: string }> = {
  license: { section: 'system', sub: 'license' },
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
const { confirmLeaveIfDirty } = useSettingsDirtyGuard()

onBeforeRouteLeave(async () => {
  return await confirmLeaveIfDirty('离开系统设置页面将丢失当前未保存的配置修改，确认离开吗？')
})
onBeforeRouteUpdate((to, from) => {
  const guardedSub = activeKey.value === 'magic_regex' || activeKey.value === 'engines'
  if (to.query.section !== from.query.section || (guardedSub && to.query.sub !== from.query.sub)) {
    return confirmLeaveIfDirty()
  }
})
const visibleTabs = computed(() =>
  TABS.filter((t) => hasPermission(t.permission ?? null, auth.permissions)),
)
const visibleTabKeys = computed(() => new Set(visibleTabs.value.map((t) => t.key)))

const searchQuery = ref('')
const searchOpen = ref(false)
const searchBoxRef = ref<HTMLElement | null>(null)

function handleSearchOutside(e: MouseEvent) {
  if (!searchOpen.value) return
  if (searchBoxRef.value && !searchBoxRef.value.contains(e.target as Node)) {
    searchOpen.value = false
  }
}

onMounted(() => {
  document.addEventListener('mousedown', handleSearchOutside)
})

onBeforeUnmount(() => {
  document.removeEventListener('mousedown', handleSearchOutside)
})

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
  if (key === 'dl302' && sub === 'edge') {
    void router.replace({
      path: route.path,
      query: { section: 'plugins', builtin: 'edge_gateway' },
    })
    return true
  }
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
  if (target) {
    void router.replace(target)
    return true
  }
  const legacy = LEGACY_SECTION_MAP[key]
  if (legacy) {
    const nextQuery: Record<string, string> = { section: legacy.section }
    const effSub = String(subValue ?? route.query.sub ?? '').trim() || legacy.sub
    if (effSub) nextQuery.sub = effSub
    void router.replace({ path: route.path, query: nextQuery })
    return true
  }
  return false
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

async function selectTab(key: string) {
  if (!visibleTabKeys.value.has(key) || key === activeKey.value) return
  const ok = await confirmLeaveIfDirty('切换设置分区将丢失当前分区未保存的配置修改，确认继续吗？')
  if (!ok) return
  activeKey.value = key
  void router.replace({
    path: route.path,
    query: { section: key },
  })
}

async function jumpToShortcut(item: SearchShortcut) {
  if (!shortcutPermitted(item)) return
  if (
    item.path ||
    item.section !== activeKey.value ||
    (item.sub && item.sub !== String(route.query.sub || ''))
  ) {
    const ok = await confirmLeaveIfDirty('跳转将丢失当前分区未保存的配置修改，确认继续吗？')
    if (!ok) return
  }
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
  if (item.builtin) query.builtin = item.builtin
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
    <div class="shrink-0 bg-[hsl(var(--background)/0.86)] backdrop-blur-md lg:sticky lg:top-0 lg:z-20">
      <div class="mx-auto w-full max-w-[1680px] px-4 pt-3 pb-2 sm:px-6">
        <div class="flex flex-col gap-2 rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-2 shadow-sm lg:flex-row lg:items-center lg:justify-between">
        <!-- 横排 8 Tab（全断点自适应换行防裁切，避免平板/窄屏静默截断末项） -->
        <nav
          class="flex min-w-0 flex-1 flex-wrap items-center gap-1"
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
        <div ref="searchBoxRef" class="relative w-full shrink-0 lg:w-44 xl:w-56">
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
      <div class="mx-auto w-full max-w-[1680px] px-4 pt-3 pb-8 sm:px-6">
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
