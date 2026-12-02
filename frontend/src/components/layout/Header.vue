<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  ArrowUpCircle,
  BookOpen,
  Bot,
  ChevronDown,
  Command,
  ExternalLink,
  HelpCircle,
  LogOut,
  Moon,
  RefreshCw,
  Search,
  Settings,
  Sun,
  X,
} from 'lucide-vue-next'
import { useTheme } from '@/composables/useTheme'
import { useOnboarding } from '@/composables/useOnboarding'
import { useAgentDrawer } from '@/composables/useAgentDrawer'
import { useToast } from '@/composables/useToast'
import { checkLatestVersion, getHealth, type VersionCheckOut } from '@/api/health'
import { TASK_READ } from '@/constants/permissions'
import { hasPermission } from '@/lib/permission'
import {
  filterVisibleNavItems,
  isNavGroupActive,
  isNavPathActive,
  type AppNavItem,
} from '@/constants/navigation'
import { useAuthStore } from '@/stores/auth'
import HeaderLogButton from './HeaderLogButton.vue'

const route = useRoute()
const router = useRouter()
const { theme, toggleTheme } = useTheme()
const { start: startOnboarding } = useOnboarding()
const { toggleDrawer: toggleAgentDrawer } = useAgentDrawer()
const { toast } = useToast()
const authStore = useAuthStore()

const canReadLogs = computed(() => hasPermission(TASK_READ, authStore.permissions))
const navItems = computed(() => filterVisibleNavItems(authStore.permissions))

// --- Navigation dropdown state ---
const headerRef = ref<HTMLElement | null>(null)
const openGroupId = ref<string | null>(null)
const userMenuOpen = ref(false)
const compactSearchOpen = ref(false)

// --- Global quick search ---
const searchQuery = ref('')
const searchInputRef = ref<HTMLInputElement | null>(null)
const compactSearchInputRef = ref<HTMLInputElement | null>(null)

// --- User, build version & GitHub release check ---
const userName = computed(() => authStore.user?.username || '用户')
const userInitial = computed(() => {
  const s = (userName.value || 'U').trim()
  return s ? s.charAt(0).toUpperCase() : 'U'
})
const buildTag = ref<string>('v2.37.12')
const buildSha = ref<string | null>(null)
const githubUrl = ref<string>('https://github.com/hufangchao123/cloudautostrm')
const versionCheck = ref<VersionCheckOut | null>(null)
const checkingVersion = ref(false)
const hasUpdate = computed(() => Boolean(versionCheck.value?.has_update))
const versionText = computed(() => {
  const tag = (buildTag.value || '').trim() || 'v2.37.12'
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

function submitGlobalSearch() {
  const q = searchQuery.value.trim()
  closeAllMenus()
  if (!q) {
    router.push('/discover')
    return
  }
  router.push({ path: '/discover', query: { q } })
  searchInputRef.value?.blur()
  compactSearchInputRef.value?.blur()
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

function openCommandPalette() {
  closeAllMenus()
  window.dispatchEvent(new CustomEvent('cloudautostrm:open-command-palette'))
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
    buildTag.value = health.build_tag || health.version || 'v2.37.11'
    buildSha.value = health.build_sha || null
    if (health.github_url) githubUrl.value = health.github_url
  } catch {
    buildTag.value = 'v2.37.11'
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
              class="pointer-events-none absolute left-3.5 top-1/2 h-4 w-4 -translate-y-1/2 text-[hsl(var(--muted-foreground))] transition-colors group-focus-within:text-[var(--apple-gold)]"
            />
            <input
              ref="searchInputRef"
              v-model="searchQuery"
              type="text"
              placeholder="搜索影视 / TMDB..."
              class="h-11 w-40 rounded-full border-0 bg-[var(--apple-recessed)] pl-9 pr-8 text-[13px] text-[hsl(var(--foreground))] placeholder:text-[hsl(var(--muted-foreground)/0.75)] transition-all duration-200 focus:w-52 focus:bg-[var(--apple-pill-active)] focus:outline-none focus:ring-2 focus:ring-[var(--apple-gold-ring)]"
              @keydown.enter="submitGlobalSearch"
            />
            <kbd
              class="pointer-events-none absolute right-3 top-1/2 -translate-y-1/2 font-mono text-[10.5px] text-[hsl(var(--muted-foreground))]"
            >
              /
            </kbd>
          </div>
        </div>

        <!-- Compact Spotlight Search button (md..lg and mobile) -->
        <div class="relative xl:hidden" data-tour="global-search">
          <button
            type="button"
            class="cinema-ghost-ico"
            title="全局影视搜索 (/)"
            @click="toggleCompactSearch"
          >
            <Search :size="17" />
          </button>

          <div
            v-if="compactSearchOpen"
            class="cinema-dropdown absolute right-0 top-[calc(100%+12px)] z-50 w-[min(300px,calc(100vw-24px))] p-2.5"
          >
            <div class="relative flex items-center gap-1.5">
              <Search class="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[hsl(var(--muted-foreground))]" />
              <input
                ref="compactSearchInputRef"
                v-model="searchQuery"
                type="text"
                placeholder="输入片名回车搜索 TMDB..."
                class="h-10 w-full rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] pl-9 pr-8 text-xs text-[hsl(var(--foreground))] placeholder:text-[hsl(var(--muted-foreground)/0.75)] focus:border-[var(--apple-gold)] focus:outline-none"
                @keydown.enter="submitGlobalSearch"
              />
              <button
                type="button"
                class="absolute right-2 top-1/2 -translate-y-1/2 rounded-lg p-1 text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                @click="compactSearchOpen = false"
              >
                <X :size="14" />
              </button>
            </div>
          </div>
        </div>

        <!-- Global Ctrl+K Command Palette Quick Jump Trigger -->
        <button
          type="button"
          class="cinema-ghost-ico gap-1.5 sm:w-auto sm:px-2.5"
          title="功能快捷直达 (Ctrl+K)"
          aria-label="功能快捷直达"
          @click="openCommandPalette"
        >
          <Command :size="15" />
          <kbd class="hidden font-mono text-[10.5px] text-[hsl(var(--muted-foreground))] min-[1280px]:inline">⌘K</kbd>
        </button>

        <!-- Global AI Agent Quick Drawer Trigger -->
        <button
          v-if="canReadLogs"
          type="button"
          class="cinema-ghost-ico"
          :class="route.path === '/agent' ? 'text-[var(--apple-gold)]' : ''"
          title="AI 智能体助手（随时呼出对话抽屉）"
          aria-label="AI 智能体助手"
          @click="route.path === '/agent' ? null : toggleAgentDrawer()"
        >
          <Bot :size="18" class="text-[var(--apple-gold)]" />
        </button>

        <!-- 24h Running Logs Quick Button -->
        <HeaderLogButton v-if="canReadLogs" />

        <!-- GitHub Repository Quick Link (+ new version indicator) -->
        <a
          :href="hasUpdate && versionCheck?.release_url ? versionCheck.release_url : githubUrl"
          target="_blank"
          rel="noopener noreferrer"
          class="cinema-ghost-ico relative"
          :title="hasUpdate && versionCheck?.latest_version ? `发现新版本 ${versionCheck.latest_version} · 前往 GitHub` : `GitHub 项目仓库 · ${versionText}`"
          aria-label="GitHub 项目仓库"
        >
          <svg
            viewBox="0 0 24 24"
            class="h-[18px] w-[18px] fill-current"
            aria-hidden="true"
          >
            <path d="M12 0C5.37 0 0 5.37 0 12c0 5.31 3.435 9.795 8.205 11.385.6.105.825-.255.825-.57 0-.285-.015-1.23-.015-2.235-3.015.555-3.795-.735-4.035-1.41-.135-.345-.72-1.41-1.23-1.695-.42-.225-1.02-.78-.015-.795.945-.015 1.62.87 1.845 1.23 1.08 1.815 2.805 1.305 3.495.99.105-.78.42-1.305.765-1.605-2.67-.3-5.46-1.335-5.46-5.925 0-1.305.465-2.385 1.23-3.225-.12-.3-.54-1.53.12-3.18 0 0 1.005-.315 3.3 1.23.96-.27 1.98-.405 3-.405s2.04.135 3 .405c2.295-1.56 3.3-1.23 3.3-1.23.66 1.65.24 2.88.12 3.18.765.84 1.23 1.905 1.23 3.225 0 4.605-2.805 5.625-5.475 5.925.435.375.81 1.095.81 2.22 0 1.605-.015 2.895-.015 3.3 0 .315.225.69.825.57A12.02 12.02 0 0 0 24 12c0-6.63-5.37-12-12-12z" />
          </svg>
          <span
            v-if="hasUpdate"
            class="absolute top-2 right-2 h-2 w-2 rounded-full bg-emerald-500 ring-2 ring-[hsl(var(--card))]"
          />
        </a>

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

        <!-- User Account Dropdown Menu -->
        <div class="relative shrink-0">
          <button
            type="button"
            class="inline-flex h-10 sm:h-11 items-center gap-1.5 sm:gap-2 rounded-full border-0 bg-transparent pl-1 pr-1 sm:pr-2.5 text-[13.5px] font-medium text-[hsl(var(--foreground))] transition hover:bg-[var(--apple-pill-hover)] cursor-pointer"
            :title="`${userName} · ${versionText}`"
            @click="toggleUserMenu"
          >
            <span class="mp-gradient-btn flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-xs font-semibold text-[hsl(var(--primary-foreground))]">
              {{ userInitial }}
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
                v-if="hasUpdate && versionCheck?.release_url"
                :href="versionCheck.release_url"
                target="_blank"
                rel="noopener noreferrer"
                class="flex w-full items-center gap-2.5 rounded-xl bg-emerald-500/10 px-3 py-2 text-left text-xs font-medium text-emerald-700 transition hover:bg-emerald-500/15 dark:text-emerald-300"
                @click="closeAllMenus"
              >
                <ArrowUpCircle :size="14" />
                <span class="flex-1 truncate">查看新版本 {{ versionCheck.latest_version }}</span>
                <ExternalLink :size="12" class="opacity-70" />
              </a>

              <a
                :href="githubUrl"
                target="_blank"
                rel="noopener noreferrer"
                class="flex w-full items-center gap-2.5 rounded-xl px-3 py-2 text-left text-xs font-medium text-[hsl(var(--foreground)/0.85)] transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))]"
                @click="closeAllMenus"
              >
                <ExternalLink :size="14" class="text-[hsl(var(--muted-foreground))]" />
                <span>GitHub 项目主页</span>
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
