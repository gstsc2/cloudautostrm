<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  ArrowUpCircle,
  BookOpen,
  ChevronDown,
  CornerDownLeft,
  ExternalLink,
  Film,
  HelpCircle,
  LogOut,
  Moon,
  RefreshCw,
  Search,
  Send,
  Settings,
  Sun,
  X,
} from 'lucide-vue-next'
import { useTheme } from '@/composables/useTheme'
import { useOnboarding } from '@/composables/useOnboarding'
import { useToast } from '@/composables/useToast'
import { checkLatestVersion, getHealth, type VersionCheckOut } from '@/api/health'
import { TASK_READ } from '@/constants/permissions'
import { filterQuickCommands, type QuickCommandEntry } from '@/constants/quickCommands'
import { useTasksQuery } from '@/hooks/queries/tasks'
import { hasPermission } from '@/lib/permission'
import {
  filterVisibleNavItems,
  isNavGroupActive,
  isNavPathActive,
  type AppNavItem,
} from '@/constants/navigation'
import { useAuthStore } from '@/stores/auth'
import HeaderShortcutsPopover from './HeaderShortcutsPopover.vue'

const route = useRoute()
const router = useRouter()
const { theme, toggleTheme } = useTheme()
const { start: startOnboarding } = useOnboarding()
const { toast } = useToast()
const authStore = useAuthStore()

const canReadLogs = computed(() => hasPermission(TASK_READ, authStore.permissions))
const navItems = computed(() => filterVisibleNavItems(authStore.permissions))

// --- Navigation dropdown state ---
const headerRef = ref<HTMLElement | null>(null)
const openGroupId = ref<string | null>(null)
const userMenuOpen = ref(false)
const compactSearchOpen = ref(false)

// --- Global quick search (Omnibox v3.3.2 UX-INV-3) ---
const searchQuery = ref('')
const searchInputRef = ref<HTMLInputElement | null>(null)
const compactSearchInputRef = ref<HTMLInputElement | null>(null)
const omniboxFocused = ref(false)
const omniboxOpen = ref(false)
const activeIndex = ref(-1)

const { data: omniboxTasks } = useTasksQuery(
  () => authStore.isAuthenticated && canReadLogs.value && omniboxFocused.value,
)

const omniboxCommandHits = computed<QuickCommandEntry[]>(() => {
  const q = searchQuery.value.trim()
  if (!q) return []
  return filterQuickCommands(q, authStore.permissions).slice(0, 4)
})

const omniboxTaskHits = computed(() => {
  const q = searchQuery.value.trim().toLowerCase()
  if (!q || !canReadLogs.value) return []
  const list = omniboxTasks.value || []
  return list
    .filter((t) => String(t.taskname || '').toLowerCase().includes(q))
    .slice(0, 3)
})

type OmniboxOption =
  | { kind: 'command'; key: string; label: string; desc: string; to: string; icon: QuickCommandEntry['icon'] }
  | { kind: 'task'; key: string; label: string; desc: string; taskname: string }
  | { kind: 'discover'; key: string; label: string; query: string }

const omniboxFlatOptions = computed<OmniboxOption[]>(() => {
  const q = searchQuery.value.trim()
  if (!q) return []
  const opts: OmniboxOption[] = []
  for (const cmd of omniboxCommandHits.value) {
    opts.push({ kind: 'command', key: `cmd:${cmd.id}`, label: cmd.label, desc: cmd.desc, to: cmd.to, icon: cmd.icon })
  }
  for (const t of omniboxTaskHits.value) {
    opts.push({
      kind: 'task',
      key: `task:${t.id}`,
      label: t.taskname,
      desc: t.savepath || '我的追剧任务',
      taskname: t.taskname,
    })
  }
  if (canReadLogs.value) {
    opts.push({
      kind: 'discover',
      key: 'discover:fallback',
      label: `去影视发现搜索「${q}」`,
      query: q,
    })
  }
  return opts
})

watch(searchQuery, () => {
  activeIndex.value = -1
})

// --- User, build version & GitHub release check ---
const userName = computed(() => authStore.user?.username || '用户')
const userInitial = computed(() => {
  const s = (userName.value || 'U').trim()
  return s ? s.charAt(0).toUpperCase() : 'U'
})
const buildTag = ref<string>('')

function safeExternalHttpUrl(raw: string | null | undefined): string | undefined {
  const s = String(raw || '').trim()
  if (!s) return undefined
  try {
    const parsed = new URL(s)
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
      return parsed.href
    }
  } catch {
    return undefined
  }
  return undefined
}
const buildSha = ref<string | null>(null)
const githubUrl = ref<string>('https://github.com/hufangchao123/cloudautostrm')
const telegramGroupUrl = ref<string>('')
const versionCheck = ref<VersionCheckOut | null>(null)
const checkingVersion = ref(false)
const hasUpdate = computed(() => Boolean(versionCheck.value?.has_update))
const versionText = computed(() => {
  const tag = (buildTag.value || '').trim() || '—'
  const sha = (buildSha.value || '').trim()
  if (sha && sha !== 'local' && sha !== 'cloudautostrm-full') return `${tag} (${sha.slice(0, 7)})`
  return tag
})

async function handleCheckVersion(manual = true) {
  if (checkingVersion.value) return
  checkingVersion.value = true
  try {
    const res = await checkLatestVersion(manual)
    versionCheck.value = res
    if (res.github_url) githubUrl.value = res.github_url
    if (manual) {
      if (!res.ok) {
        toast.error(res.message || '检查版本更新失败')
      } else if (res.has_update) {
        toast.info(res.message, { description: '可点击下方「查看新版本」前往 GitHub Releases' })
      } else {
        toast.success(res.message)
      }
    }
  } catch (e: any) {
    if (manual) toast.error(e?.message || '检查版本更新失败')
  } finally {
    checkingVersion.value = false
  }
}

function closeAllMenus() {
  openGroupId.value = null
  userMenuOpen.value = false
  compactSearchOpen.value = false
  omniboxOpen.value = false
  activeIndex.value = -1
}

function isDirectNavItem(item: AppNavItem): boolean {
  return Boolean(item.path) || (item.children?.length === 1 && Boolean(item.children[0]?.path))
}

function getDirectTargetPath(item: AppNavItem): string | undefined {
  if (item.path) return item.path
  if (item.children?.length === 1) return item.children[0].path
  return undefined
}

function getTopTourAttr(item: AppNavItem): string | undefined {
  if (item.tour) return item.tour
  if (item.children?.length === 1) return item.children[0].tour
  return undefined
}

function handleTopNavClick(item: AppNavItem) {
  userMenuOpen.value = false
  compactSearchOpen.value = false
  const directPath = getDirectTargetPath(item)
  if (directPath) {
    openGroupId.value = null
    router.push(directPath)
    return
  }
  openGroupId.value = openGroupId.value === item.id ? null : item.id
}

function navigateChild(path?: string) {
  if (!path) return
  closeAllMenus()
  router.push(path)
}

function handleOmniboxFocus() {
  omniboxFocused.value = true
  omniboxOpen.value = true
}

function selectOmniboxOption(opt: OmniboxOption) {
  closeAllMenus()
  searchInputRef.value?.blur()
  compactSearchInputRef.value?.blur()
  if (opt.kind === 'command') {
    void router.push(opt.to)
  } else if (opt.kind === 'task') {
    void router.push({ path: '/tasks', query: { q: opt.taskname } })
  } else if (canReadLogs.value) {
    void router.push({ path: '/discover', query: { q: opt.query } })
  }
}

function submitGlobalSearch() {
  const q = searchQuery.value.trim()
  closeAllMenus()
  searchInputRef.value?.blur()
  compactSearchInputRef.value?.blur()
  if (!canReadLogs.value) {
    return
  }
  if (!q) {
    void router.push('/discover')
    return
  }
  void router.push({ path: '/discover', query: { q } })
}

function handleOmniboxKeydown(e: KeyboardEvent) {
  // UX-INV-3: 严禁劫持中文/日文等 IME 输入法选词回车
  if (e.isComposing || e.keyCode === 229) return
  if (e.key === 'Escape') {
    e.preventDefault()
    omniboxOpen.value = false
    activeIndex.value = -1
    return
  }
  const opts = omniboxFlatOptions.value
  if (e.key === 'ArrowDown') {
    if (opts.length > 0) {
      e.preventDefault()
      omniboxOpen.value = true
      activeIndex.value = activeIndex.value < opts.length - 1 ? activeIndex.value + 1 : 0
    }
    return
  }
  if (e.key === 'ArrowUp') {
    if (opts.length > 0) {
      e.preventDefault()
      omniboxOpen.value = true
      activeIndex.value = activeIndex.value > 0 ? activeIndex.value - 1 : opts.length - 1
    }
    return
  }
  if (e.key === 'Enter') {
    e.preventDefault()
    if (activeIndex.value >= 0 && opts[activeIndex.value]) {
      selectOmniboxOption(opts[activeIndex.value])
      return
    }
    submitGlobalSearch()
  }
}

function toggleCompactSearch() {
  openGroupId.value = null
  userMenuOpen.value = false
  compactSearchOpen.value = !compactSearchOpen.value
  if (compactSearchOpen.value) {
    nextTick(() => compactSearchInputRef.value?.focus())
  }
}

function toggleUserMenu() {
  openGroupId.value = null
  compactSearchOpen.value = false
  userMenuOpen.value = !userMenuOpen.value
}

function openGuide() {
  closeAllMenus()
  startOnboarding()
}

async function handleLogout() {
  closeAllMenus()
  try {
    await authStore.logout()
  } catch {
    // ignore
  }
  router.push('/login')
}

function handleDocumentClick(e: MouseEvent) {
  const el = headerRef.value
  if (!el) return
  if (!el.contains(e.target as Node)) {
    closeAllMenus()
  }
}

function handleGlobalKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape') {
    if (openGroupId.value || userMenuOpen.value || compactSearchOpen.value) {
      closeAllMenus()
    }
    return
  }
  const target = e.target as HTMLElement | null
  const tag = target?.tagName?.toLowerCase()
  if (tag === 'input' || tag === 'textarea' || tag === 'select' || target?.isContentEditable) return
  if (e.altKey && !e.ctrlKey && !e.metaKey && e.key.toLowerCase() === 'l' && canReadLogs.value) {
    e.preventDefault()
    closeAllMenus()
    router.push('/logs')
    return
  }
  if (e.key !== '/' || e.ctrlKey || e.metaKey || e.altKey) return
  e.preventDefault()
  if (searchInputRef.value && searchInputRef.value.offsetParent !== null) {
    searchInputRef.value.focus()
  } else {
    compactSearchOpen.value = true
    nextTick(() => compactSearchInputRef.value?.focus())
  }
}

function handleTourExpandGroup(event: Event) {
  const detail = (event as CustomEvent<{ groupId?: string }>).detail
  const gid = detail?.groupId
  if (!gid) return
  const targetGroup = navItems.value.find((g) => g.id === gid)
  if (!targetGroup || isDirectNavItem(targetGroup)) {
    openGroupId.value = null
    return
  }
  userMenuOpen.value = false
  compactSearchOpen.value = false
  openGroupId.value = gid
}

watch(
  () => route.fullPath,
  () => {
    closeAllMenus()
  },
)

onMounted(async () => {
  window.addEventListener('keydown', handleGlobalKeydown)
  window.addEventListener('casx:expand-nav-group', handleTourExpandGroup)
  document.addEventListener('mousedown', handleDocumentClick)
  try {
    const health = await getHealth()
    buildTag.value = health.build_tag || health.version || ''
    buildSha.value = health.build_sha || null
    if (health.github_url) githubUrl.value = health.github_url
    if (typeof health.telegram_group_url === 'string') {
      telegramGroupUrl.value = health.telegram_group_url
    }
  } catch {
    buildTag.value = ''
    buildSha.value = null
  }
  void handleCheckVersion(false)
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', handleGlobalKeydown)
  window.removeEventListener('casx:expand-nav-group', handleTourExpandGroup)
  document.removeEventListener('mousedown', handleDocumentClick)
})
</script>

<template>
  <div ref="headerRef" class="cinema-topbar-wrap shrink-0">
    <header class="cinema-topbar">
      <!-- Left: Brand Emblem (F-079: mobile drawer hamburger removed; MobileNav is sole mobile primary nav) -->
      <div class="flex min-w-0 shrink items-center gap-1.5 sm:gap-2">
        <button
          type="button"
          class="group flex min-w-0 items-center gap-2 sm:gap-2.5 rounded-full py-1 pl-0.5 pr-1 sm:pr-2 text-left transition hover:opacity-85 cursor-pointer"
          @click="router.push('/')"
        >
          <div class="relative flex h-8 w-8 sm:h-9 sm:w-9 shrink-0 items-center justify-center rounded-[11px] bg-[hsl(var(--primary))] p-0.5 shadow-sm transition-transform duration-200 group-hover:scale-105">
            <img src="/icon-192x192.png" alt="cloudautostrm" class="h-full w-full rounded-[9px] object-cover" />
          </div>
          <div class="hidden min-w-0 leading-tight sm:block md:hidden lg:block">
            <div class="flex min-w-0 items-center gap-1.5 text-[15.5px] font-semibold tracking-[-0.03em] text-[hsl(var(--foreground))]">
              <span class="truncate">cloudautostrm</span>
              <span class="h-1.5 w-1.5 shrink-0 rounded-full bg-[hsl(var(--cinema-gold))]" />
            </div>
          </div>
        </button>
      </div>

      <!-- Center: Locked 44px Apple Liquid Glass Borderless Floating Nav Pills (F-144 3-tier @container responsive) -->
      <nav
        class="cinema-nav-dock hidden md:inline-flex"
        aria-label="主导航"
      >
        <div
          v-for="(item, idx) in navItems"
          :key="item.id"
          class="relative"
        >
          <button
            type="button"
            :title="item.label"
            :aria-label="item.label"
            :data-tour="getTopTourAttr(item)"
            class="cinema-nav-pill"
            :class="[
              isNavGroupActive(route.path, item) || openGroupId === item.id
                ? 'cinema-nav-pill--active'
                : '',
            ]"
            @click="handleTopNavClick(item)"
          >
            <component :is="item.icon" :size="16" class="shrink-0" />
            <span class="nav-label">{{ item.label }}</span>
            <ChevronDown
              v-if="!isDirectNavItem(item)"
              :size="13"
              class="nav-chevron shrink-0 opacity-60 transition-transform duration-200"
              :class="openGroupId === item.id ? 'rotate-180' : ''"
            />
          </button>

          <!-- 97% High-Legibility Satin Dropdown Popover (F-144 edge-aligned to avoid viewport clipping) -->
          <div
            v-if="!isDirectNavItem(item) && openGroupId === item.id"
            class="cinema-dropdown absolute top-[calc(100%+12px)] z-50 min-w-[224px] p-2"
            :class="
              idx === 0
                ? 'left-0'
                : idx === navItems.length - 1
                  ? 'right-0'
                  : 'left-1/2 -translate-x-1/2'
            "
          >
            <div class="px-3 pt-1.5 pb-1.5 text-[11px] font-semibold tracking-wider text-[hsl(var(--muted-foreground))]">
              {{ item.label }}
            </div>
            <div class="flex flex-col gap-0.5">
              <button
                v-for="child in item.children"
                :key="child.id"
                type="button"
                :data-tour="child.tour"
                class="flex w-full items-center gap-2.5 rounded-[13px] px-3 py-2.5 text-left text-[13.5px] font-medium transition-all cursor-pointer"
                :class="
                  isNavPathActive(route.path, child.path)
                    ? 'bg-[var(--apple-gold-soft)] font-semibold text-[var(--apple-gold)]'
                    : 'text-[hsl(var(--foreground))] hover:bg-[var(--apple-recessed)]'
                "
                @click="navigateChild(child.path)"
              >
                <component :is="child.icon" :size="15" class="shrink-0" />
                <span class="flex-1 truncate">{{ child.label }}</span>
                <span
                  v-if="child.proOnly"
                  class="shrink-0 rounded-full border border-[#E5B869]/50 bg-[#E5B869]/15 px-1.5 py-0.5 text-[10px] font-semibold leading-none text-[#795018] dark:text-[#E5B869]"
                >Pro</span>
              </button>
            </div>
          </div>
        </div>
      </nav>

      <!-- Right: Borderless Translucent Utilities (44px XL Scale, F-077 mobile responsive) -->
      <div class="flex min-w-0 shrink items-center gap-1 sm:gap-1.5">
        <!-- Full inline Spotlight Search (xl+) -->
        <div class="hidden xl:block" data-tour="global-search">
          <div class="group relative">
            <Search
              class="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[hsl(var(--muted-foreground))] transition-colors group-focus-within:text-[var(--apple-gold)]"
            />
            <input
              ref="searchInputRef"
              v-model="searchQuery"
              type="text"
              data-testid="header-omnibox-input"
              :aria-label="canReadLogs ? '全局搜索功能、追剧任务或片名' : '搜索站内功能与设置'"
              :placeholder="canReadLogs ? '搜功能、追剧或片名…' : '搜功能与设置…'"
              class="h-11 w-48 rounded-full border-0 bg-[var(--apple-recessed)] pl-8 pr-6 text-[13px] text-[hsl(var(--foreground))] placeholder:text-[hsl(var(--muted-foreground)/0.75)] transition-all duration-200 focus:w-64 focus:bg-[var(--apple-pill-active)] focus:outline-none focus:ring-2 focus:ring-[var(--apple-gold-ring)]"
              @focus="handleOmniboxFocus"
              @keydown="handleOmniboxKeydown"
            />
            <kbd
              class="pointer-events-none absolute right-2.5 top-1/2 -translate-y-1/2 font-mono text-[10.5px] text-[hsl(var(--muted-foreground))]"
            >
              /
            </kbd>

            <!-- Omnibox 混合联想下拉 -->
            <div
              v-if="omniboxOpen && searchQuery.trim() && omniboxFlatOptions.length > 0"
              data-testid="header-omnibox-dropdown"
              class="cinema-dropdown absolute right-0 top-[calc(100%+10px)] z-50 w-80 overflow-hidden p-1.5"
            >
              <template v-if="omniboxCommandHits.length > 0">
                <div class="px-2.5 pt-1 pb-1 text-[10.5px] font-semibold tracking-wider text-[hsl(var(--muted-foreground))]">
                  站内功能与设置
                </div>
                <button
                  v-for="(cmd, idx) in omniboxCommandHits"
                  :key="`cmd:${cmd.id}`"
                  type="button"
                  class="flex w-full items-center gap-2 rounded-xl px-2.5 py-2 text-left text-xs transition cursor-pointer"
                  :class="activeIndex === idx ? 'bg-[var(--apple-gold-soft)] text-[hsl(var(--foreground))]' : 'text-[hsl(var(--foreground))] hover:bg-[var(--apple-recessed)]'"
                  @mousedown.prevent="selectOmniboxOption(omniboxFlatOptions[idx])"
                >
                  <component :is="cmd.icon" :size="14" class="shrink-0 text-[hsl(var(--primary))]" />
                  <div class="min-w-0 flex-1">
                    <div class="truncate font-medium">{{ cmd.label }}</div>
                    <div class="truncate text-[10.5px] text-[hsl(var(--muted-foreground))]">{{ cmd.desc }}</div>
                  </div>
                </button>
              </template>

              <template v-if="omniboxTaskHits.length > 0">
                <div class="mt-1 px-2.5 pt-1 pb-1 text-[10.5px] font-semibold tracking-wider text-[hsl(var(--muted-foreground))]">
                  我的追剧任务
                </div>
                <button
                  v-for="(t, tidx) in omniboxTaskHits"
                  :key="`task:${t.id}`"
                  type="button"
                  class="flex w-full items-center gap-2 rounded-xl px-2.5 py-2 text-left text-xs transition cursor-pointer"
                  :class="activeIndex === omniboxCommandHits.length + tidx ? 'bg-[var(--apple-gold-soft)] text-[hsl(var(--foreground))]' : 'text-[hsl(var(--foreground))] hover:bg-[var(--apple-recessed)]'"
                  @mousedown.prevent="selectOmniboxOption(omniboxFlatOptions[omniboxCommandHits.length + tidx])"
                >
                  <Film :size="14" class="shrink-0 text-[var(--apple-gold)]" />
                  <div class="min-w-0 flex-1">
                    <div class="truncate font-medium">{{ t.taskname }}</div>
                    <div class="truncate text-[10.5px] text-[hsl(var(--muted-foreground))]">{{ t.savepath || '查看追剧任务' }}</div>
                  </div>
                </button>
              </template>

              <template v-if="canReadLogs">
                <div class="my-1 h-px bg-[hsl(var(--border)/0.7)]" />
                <button
                  type="button"
                  class="flex w-full items-center justify-between gap-2 rounded-xl px-2.5 py-2 text-left text-xs font-medium transition cursor-pointer"
                  :class="activeIndex === omniboxFlatOptions.length - 1 ? 'bg-[var(--apple-gold-soft)] text-[hsl(var(--foreground))]' : 'text-[hsl(var(--primary))] hover:bg-[var(--apple-recessed)]'"
                  @mousedown.prevent="selectOmniboxOption(omniboxFlatOptions[omniboxFlatOptions.length - 1])"
                >
                  <span class="flex items-center gap-2 truncate">
                    <Search :size="13" class="shrink-0" />
                    <span class="truncate">去影视发现搜索「{{ searchQuery.trim() }}」</span>
                  </span>
                  <CornerDownLeft :size="12" class="shrink-0 opacity-65" />
                </button>
              </template>
            </div>
          </div>
        </div>

        <!-- Compact Spotlight Search button (md..lg and mobile) -->
        <div class="relative xl:hidden" data-tour="global-search">
          <button
            type="button"
            class="cinema-ghost-ico"
            :aria-label="canReadLogs ? '打开全局搜索' : '搜索功能与设置'"
            title="全局搜索 (/)"
            @click="toggleCompactSearch"
          >
            <Search :size="17" />
          </button>

          <div
            v-if="compactSearchOpen"
            class="cinema-dropdown absolute right-0 top-[calc(100%+10px)] z-50 w-[min(320px,calc(100vw-1.5rem))] p-2.5"
          >
            <div class="relative flex items-center gap-1.5">
              <Search class="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[hsl(var(--muted-foreground))]" />
              <input
                ref="compactSearchInputRef"
                v-model="searchQuery"
                type="text"
                :aria-label="canReadLogs ? '全局搜索功能、追剧任务或片名' : '搜索站内功能与设置'"
                :placeholder="canReadLogs ? '搜功能、追剧任务或片名…' : '搜站内功能与设置…'"
                class="h-10 w-full rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] pl-9 pr-8 text-xs text-[hsl(var(--foreground))] placeholder:text-[hsl(var(--muted-foreground)/0.75)] focus:border-[var(--apple-gold)] focus:outline-none"
                @focus="handleOmniboxFocus"
                @keydown="handleOmniboxKeydown"
              />
              <button
                type="button"
                aria-label="关闭搜索框"
                class="absolute right-2 top-1/2 -translate-y-1/2 rounded-lg p-1 text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                @click="compactSearchOpen = false"
              >
                <X :size="14" />
              </button>
            </div>
            <div v-if="searchQuery.trim() && omniboxFlatOptions.length > 0" class="mt-2 max-h-64 overflow-y-auto space-y-0.5">
              <button
                v-for="(opt, oidx) in omniboxFlatOptions"
                :key="opt.key"
                type="button"
                class="flex w-full items-center gap-2 rounded-xl px-2.5 py-2 text-left text-xs transition cursor-pointer"
                :class="activeIndex === oidx ? 'bg-[var(--apple-gold-soft)] text-[hsl(var(--foreground))]' : 'text-[hsl(var(--foreground))] hover:bg-[var(--apple-recessed)]'"
                @mousedown.prevent="selectOmniboxOption(opt)"
              >
                <Search v-if="opt.kind === 'discover'" :size="13" class="shrink-0 text-[hsl(var(--primary))]" />
                <Film v-else-if="opt.kind === 'task'" :size="13" class="shrink-0 text-[var(--apple-gold)]" />
                <component :is="opt.icon" v-else :size="13" class="shrink-0 text-[hsl(var(--primary))]" />
                <span class="truncate">{{ opt.label }}</span>
              </button>
            </div>
          </div>
        </div>

        <!-- Top-bar MP v2 Style Shortcuts Popover (replaces large HomePage toolbox card & hosts Ctrl+K entry) -->
        <HeaderShortcutsPopover v-if="canReadLogs" />

        <!-- Daylight Warm Alabaster ↔ Dark Cinema Noir Gold Toggle -->
        <button
          type="button"
          class="cinema-ghost-ico"
          :title="theme === 'dark' ? '切换日间暖白丝缎模式' : '切换夜间暗房香槟金模式'"
          @click="toggleTheme"
        >
          <Sun v-if="theme === 'dark'" :size="18" class="text-[var(--apple-gold)]" />
          <Moon v-else :size="17" />
        </button>

        <button
          v-if="hasUpdate"
          type="button"
          class="hidden shrink-0 items-center rounded-full border border-[#E5B869]/50 bg-[#E5B869]/10 px-2.5 py-1 text-xs font-medium transition hover:bg-[#E5B869]/25 md:inline-flex"
          :aria-expanded="userMenuOpen"
          @click="toggleUserMenu"
        >
          有新版本
        </button>

        <!-- User Account Dropdown Menu -->
        <div class="relative shrink-0">
          <button
            type="button"
            class="inline-flex h-10 sm:h-11 items-center gap-1.5 sm:gap-2 rounded-full border-0 bg-transparent pl-1 pr-1 sm:pr-2.5 text-[13.5px] font-medium text-[hsl(var(--foreground))] transition hover:bg-[var(--apple-pill-hover)] cursor-pointer"
            :title="`${userName} · ${versionText}`"
            @click="toggleUserMenu"
          >
            <span class="mp-gradient-btn relative flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-xs font-semibold text-[hsl(var(--primary-foreground))]">
              {{ userInitial }}
              <span v-if="hasUpdate" class="absolute right-0 top-0 size-2.5 rounded-full bg-rose-500 ring-2 ring-[hsl(var(--background))]">
                <span class="sr-only">有新版本</span>
              </span>
            </span>
            <span class="hidden max-w-[78px] truncate min-[1120px]:inline">{{ userName }}</span>
            <ChevronDown
              :size="13"
              class="hidden min-[1120px]:inline text-[hsl(var(--muted-foreground))] transition-transform duration-200"
              :class="userMenuOpen ? 'rotate-180' : ''"
            />
          </button>

          <div
            v-if="userMenuOpen"
            class="cinema-dropdown absolute right-0 top-[calc(100%+12px)] z-50 w-56 max-w-[calc(100vw-24px)] p-2"
          >
            <div class="flex items-center gap-2.5 rounded-xl bg-[hsl(var(--muted)/0.55)] px-3 py-2.5">
              <div class="mp-gradient-btn flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-xs font-bold text-[hsl(var(--primary-foreground))]">
                {{ userInitial }}
              </div>
              <div class="min-w-0 leading-tight">
                <div class="truncate text-xs font-semibold text-[hsl(var(--foreground))]">{{ userName }}</div>
                <div class="mt-0.5 flex items-center gap-1.5 font-mono text-[10.5px] text-[hsl(var(--muted-foreground))]">
                  <span class="truncate">{{ versionText }}</span>
                  <span
                    v-if="hasUpdate && versionCheck?.latest_version"
                    class="shrink-0 rounded-full bg-emerald-500/15 px-1.5 py-0.5 text-[9.5px] font-semibold text-emerald-600 dark:text-emerald-400"
                  >
                    新 {{ versionCheck.latest_version }}
                  </span>
                </div>
              </div>
            </div>

            <div class="mt-1.5 flex flex-col gap-0.5">
              <button
                type="button"
                class="flex w-full items-center gap-2.5 rounded-xl px-3 py-2 text-left text-xs font-medium text-[hsl(var(--foreground)/0.85)] transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                :disabled="checkingVersion"
                @click="handleCheckVersion(true)"
              >
                <RefreshCw :size="14" class="text-[hsl(var(--muted-foreground))]" :class="checkingVersion ? 'animate-spin' : ''" />
                <span class="flex-1">{{ checkingVersion ? '正在检查版本...' : '检查版本更新' }}</span>
                <span
                  v-if="versionCheck?.ok && !hasUpdate && versionCheck.status === 'up_to_date'"
                  class="text-[10px] text-emerald-600 dark:text-emerald-400"
                >
                  最新
                </span>
              </button>

              <a
                v-if="hasUpdate && safeExternalHttpUrl(versionCheck?.release_url)"
                :href="safeExternalHttpUrl(versionCheck?.release_url)"
                target="_blank"
                rel="noopener noreferrer"
                class="flex w-full items-center gap-2.5 rounded-xl bg-emerald-500/10 px-3 py-2 text-left text-xs font-medium text-emerald-700 transition hover:bg-emerald-500/15 dark:text-emerald-300"
                @click="closeAllMenus"
              >
                <ArrowUpCircle :size="14" />
                <span class="flex-1 truncate">查看新版本 {{ versionCheck?.latest_version }}</span>
                <ExternalLink :size="12" class="opacity-70" />
              </a>

              <a
                v-if="safeExternalHttpUrl(githubUrl)"
                :href="safeExternalHttpUrl(githubUrl)"
                target="_blank"
                rel="noopener noreferrer"
                class="flex w-full items-center gap-2.5 rounded-xl px-3 py-2 text-left text-xs font-medium text-[hsl(var(--foreground)/0.85)] transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))]"
                @click="closeAllMenus"
              >
                <ExternalLink :size="14" class="text-[hsl(var(--muted-foreground))]" />
                <span>GitHub 项目主页</span>
              </a>

              <a
                v-if="safeExternalHttpUrl(telegramGroupUrl)"
                :href="safeExternalHttpUrl(telegramGroupUrl)"
                target="_blank"
                rel="noopener noreferrer"
                class="flex w-full items-center gap-2.5 rounded-xl px-3 py-2 text-left text-xs font-medium text-[hsl(var(--foreground)/0.85)] transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))]"
                @click="closeAllMenus"
              >
                <Send :size="14" class="shrink-0 text-sky-500 dark:text-[var(--apple-gold)]" />
                <span class="shrink-0 whitespace-nowrap">Telegram 交流群</span>
              </a>

              <button
                type="button"
                class="flex w-full items-center gap-2.5 rounded-xl px-3 py-2 text-left text-xs font-medium text-[hsl(var(--foreground)/0.85)] transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                @click="navigateChild('/settings')"
              >
                <Settings :size="14" class="text-[hsl(var(--muted-foreground))]" />
                <span>系统设置</span>
              </button>

              <button
                type="button"
                class="flex w-full items-center gap-2.5 rounded-xl px-3 py-2 text-left text-xs font-medium text-[hsl(var(--foreground)/0.85)] transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                @click="navigateChild('/docs')"
              >
                <BookOpen :size="14" class="text-[hsl(var(--muted-foreground))]" />
                <span>说明文档</span>
              </button>

              <button
                type="button"
                class="flex w-full items-center gap-2.5 rounded-xl px-3 py-2 text-left text-xs font-medium text-[hsl(var(--foreground)/0.85)] transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                @click="openGuide"
              >
                <HelpCircle :size="14" class="text-[hsl(var(--muted-foreground))]" />
                <span>功能使用引导</span>
              </button>

              <div class="my-1 h-px bg-[hsl(var(--border)/0.75)]" />

              <button
                type="button"
                class="flex w-full items-center gap-2.5 rounded-xl px-3 py-2 text-left text-xs font-medium text-rose-600 transition hover:bg-rose-500/10 dark:text-rose-400 cursor-pointer"
                @click="handleLogout"
              >
                <LogOut :size="14" />
                <span>退出登录</span>
              </button>
            </div>
          </div>
        </div>
      </div>
    </header>
  </div>
</template>
