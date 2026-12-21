<script setup lang="ts">
import { computed, ref, onMounted, onBeforeUnmount, watch } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import {
  LogOut,
  PanelLeftClose,
  PanelLeftOpen,
  ChevronDown,
  Sun,
  Moon,
  HelpCircle,
  Sparkles,
} from 'lucide-vue-next'
import { useTheme } from '@/composables/useTheme'
import { useOnboarding } from '@/composables/useOnboarding'
import { getHealth } from '@/api/health'
import { useAuthStore } from '@/stores/auth'
import {
  filterVisibleNavItems,
  isNavGroupActive,
  isNavPathActive,
  type AppNavItem,
} from '@/constants/navigation'

const props = defineProps<{
  collapsed: boolean
  onToggle: () => void
  hideHeader?: boolean
  onNavigate?: () => void
}>()

const router = useRouter()
const route = useRoute()
const { theme, toggleTheme } = useTheme()
const { start: startOnboarding } = useOnboarding()

const EXPANDED_STORAGE_KEY = 'nav.expanded'

function loadExpandedGroups(): Record<string, boolean> {
  try {
    const raw = localStorage.getItem(EXPANDED_STORAGE_KEY)
    if (raw) {
      const parsed = JSON.parse(raw)
      if (parsed && typeof parsed === 'object') return parsed
    }
  } catch {
    // ignore storage errors
  }
  return { 'group-drama': true, 'group-organize': true }
}

const expandedGroups = ref<Record<string, boolean>>(loadExpandedGroups())

function persistExpanded() {
  try {
    localStorage.setItem(EXPANDED_STORAGE_KEY, JSON.stringify(expandedGroups.value))
  } catch {
    // ignore
  }
}

function toggleGroup(id: string) {
  expandedGroups.value = {
    ...expandedGroups.value,
    [id]: !expandedGroups.value[id],
  }
  persistExpanded()
}

function openGuide() {
  startOnboarding()
  props.onNavigate?.()
}

// Reactive state for user info (M-26: direct reactive computed binding to Pinia authStore)
const authStore = useAuthStore()
const userPermissions = computed(() => authStore.permissions)
const userName = computed(() => authStore.user?.username || '用户')

const userInitial = computed(() => {
  const s = (userName.value || 'U').trim()
  return s ? s.charAt(0).toUpperCase() : 'U'
})

// --- Version display (local self-hosted build info, no external GitHub jump) ---
const buildTag = ref<string>('')
const buildSha = ref<string | null>(null)

const versionText = computed(() => {
  const tag = (buildTag.value || '').trim() || '—'
  const sha = (buildSha.value || '').trim()
  if (sha && sha !== 'local' && sha !== 'cloudautostrm-full') return `${tag} (${sha.slice(0, 7)})`
  return tag
})

const navItems = computed(() => filterVisibleNavItems(userPermissions.value))

function ensureActiveGroupExpanded(currentPath: string) {
  let changed = false
  const next = { ...expandedGroups.value }
  for (const item of navItems.value) {
    if (item.children?.length && isNavGroupActive(currentPath, item)) {
      if (!next[item.id]) {
        next[item.id] = true
        changed = true
      }
    }
  }
  if (changed) {
    expandedGroups.value = next
    persistExpanded()
  }
}

watch(
  () => route.path,
  (path) => ensureActiveGroupExpanded(path),
  { immediate: true },
)

function handleTourExpandGroup(event: Event) {
  const detail = (event as CustomEvent<{ groupId?: string }>).detail
  const gid = detail?.groupId
  if (!gid) return
  if (props.collapsed) {
    props.onToggle()
  }
  if (!expandedGroups.value[gid]) {
    expandedGroups.value = { ...expandedGroups.value, [gid]: true }
    persistExpanded()
  }
}

onMounted(async () => {
  window.addEventListener('casx:expand-nav-group', handleTourExpandGroup)
  ensureActiveGroupExpanded(route.path)
  try {
    const health = await getHealth()
    buildTag.value = health.build_tag || ''
    buildSha.value = health.build_sha || null
  } catch {
    buildTag.value = ''
    buildSha.value = null
  }
})

onBeforeUnmount(() => {
  window.removeEventListener('casx:expand-nav-group', handleTourExpandGroup)
})

function navigate(path: string) {
  router.push(path)
  props.onNavigate?.()
}

function handleParentClick(item: AppNavItem) {
  if (item.path) {
    navigate(item.path)
    return
  }
  if (props.collapsed) {
    const firstChild = item.children?.find((c) => Boolean(c.path))
    if (firstChild?.path) {
      navigate(firstChild.path)
    } else {
      props.onToggle()
    }
    return
  }
  toggleGroup(item.id)
}

async function handleLogout() {
  try {
    const { useAuthStore } = await import('@/stores/auth')
    const authStore = useAuthStore()
    await authStore.logout()
  } catch {
    // ignore
  }
  router.push('/login')
}
</script>

<template>
  <aside
    class="flex h-full flex-col transition-all duration-300"
    :class="[
      hideHeader ? 'w-full' : (collapsed ? 'w-[74px]' : 'w-64'),
      hideHeader ? '' : 'mp-sidebar-surface',
    ]"
  >
    <!-- Brand header (MoviePilot V2 signature emblem) -->
    <div v-if="!hideHeader" class="flex h-16 items-center justify-between px-3.5">
      <button
        type="button"
        class="group flex min-w-0 items-center gap-2.5 overflow-hidden text-left"
        @click="navigate('/')"
      >
        <div
          class="relative flex h-9 w-9 flex-shrink-0 items-center justify-center rounded-xl bg-gradient-to-br from-[hsl(var(--primary)/0.24)] to-[hsl(var(--primary-end)/0.12)] p-1 ring-1 ring-[hsl(var(--primary)/0.35)] shadow-[0_6px_18px_-6px_hsl(var(--primary)/0.5)] transition-transform duration-200 group-hover:scale-105"
        >
          <img src="/icon-192x192.png" alt="cloudautostrm" class="h-full w-full rounded-lg object-cover" />
        </div>
        <div v-if="!collapsed" class="min-w-0 leading-tight">
          <div class="truncate bg-gradient-to-r from-[hsl(var(--foreground))] via-[hsl(var(--foreground))] to-[hsl(var(--primary))] bg-clip-text text-[15px] font-bold tracking-tight text-transparent">
            cloudautostrm
          </div>
          <div class="flex items-center gap-1 text-[10px] font-semibold uppercase tracking-widest text-[hsl(var(--muted-foreground))]">
            <Sparkles :size="10" class="text-[hsl(var(--primary))]" />
            <span>Media Hub</span>
          </div>
        </div>
      </button>

      <button
        v-if="!collapsed"
        type="button"
        class="rounded-xl p-1.5 text-[hsl(var(--muted-foreground))] transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--primary))]"
        title="收起侧栏"
        @click="onToggle"
      >
        <PanelLeftClose :size="17" />
      </button>
    </div>

    <!-- Collapsed expand button -->
    <div v-if="!hideHeader && collapsed" class="mb-1 flex justify-center px-2">
      <button
        type="button"
        class="flex h-8 w-10 items-center justify-center rounded-xl text-[hsl(var(--muted-foreground))] transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--primary))]"
        title="展开侧栏"
        @click="onToggle"
      >
        <PanelLeftOpen :size="17" />
      </button>
    </div>

    <!-- Grouped Nav items (6 top-level groups + collapsible children) -->
    <nav class="mt-1 flex flex-1 flex-col gap-1.5 overflow-y-auto px-3 pb-3">
      <div v-for="item in navItems" :key="item.id" class="flex flex-col gap-1">
        <!-- Top-level item -->
        <button
          type="button"
          :data-tour="item.tour"
          class="group relative flex w-full items-center gap-3 rounded-xl px-3 py-2.5 text-[13.5px] font-medium transition-all duration-200 cursor-pointer"
          :class="[
            collapsed ? 'justify-center px-0' : '',
            item.path && isNavPathActive(route.path, item.path)
              ? 'mp-gradient-btn font-semibold text-[hsl(var(--primary-foreground))]'
              : isNavGroupActive(route.path, item)
                ? 'bg-[hsl(var(--accent))] text-[hsl(var(--foreground))] font-semibold ring-1 ring-[hsl(var(--border))]'
                : 'text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent)/0.8)] hover:text-[hsl(var(--foreground))]',
          ]"
          :title="collapsed ? item.label : undefined"
          @click="handleParentClick(item)"
        >
          <component
            :is="item.icon"
            :size="19"
            class="flex-shrink-0 transition-transform duration-200 group-hover:scale-105"
          />
          <span v-if="!collapsed" class="flex-1 truncate text-left">{{ item.label }}</span>
          <ChevronDown
            v-if="!collapsed && item.children?.length"
            :size="15"
            class="flex-shrink-0 opacity-70 transition-transform duration-200"
            :class="expandedGroups[item.id] ? 'rotate-0' : '-rotate-90'"
          />
        </button>

        <!-- Sub-items -->
        <div
          v-if="!collapsed && item.children?.length && expandedGroups[item.id]"
          class="ml-4 flex flex-col gap-1 border-l border-[hsl(var(--primary)/0.22)] pl-3 py-0.5"
        >
          <button
            v-for="child in item.children"
            :key="child.id"
            type="button"
            :data-tour="child.tour"
            class="group flex items-center gap-2.5 rounded-xl px-3 py-2 text-[13px] font-medium transition-all duration-200 cursor-pointer"
            :class="
              isNavPathActive(route.path, child.path)
                ? 'mp-gradient-btn font-semibold text-[hsl(var(--primary-foreground))]'
                : 'text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent)/0.75)] hover:text-[hsl(var(--foreground))]'
            "
            @click="child.path && navigate(child.path)"
          >
            <component :is="child.icon" :size="15" class="flex-shrink-0" />
            <span class="flex-1 truncate text-left">{{ child.label }}</span>
            <span
              v-if="child.proOnly"
              class="shrink-0 rounded-full border border-[#E5B869]/50 bg-[#E5B869]/15 px-1.5 py-0.5 text-[10px] font-semibold leading-none text-[#795018] dark:text-[#E5B869]"
            >Pro</span>
          </button>
        </div>
      </div>
    </nav>

    <!-- Bottom utility & profile dock -->
    <div class="border-t border-[hsl(var(--border)/0.7)] p-3">
      <!-- Quick utility strip -->
      <div
        class="mb-2.5 flex items-center gap-1.5"
        :class="collapsed ? 'flex-col' : 'justify-between'"
      >
        <button
          type="button"
          class="flex items-center justify-center gap-1.5 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.45)] px-2.5 py-1.5 text-xs font-medium text-[hsl(var(--muted-foreground))] transition hover:border-[hsl(var(--primary)/0.4)] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] cursor-pointer"
          :class="collapsed ? 'h-9 w-10 px-0' : 'flex-1'"
          title="使用引导"
          @click="openGuide"
        >
          <HelpCircle :size="15" class="flex-shrink-0" />
          <span v-if="!collapsed">引导</span>
        </button>

        <button
          type="button"
          class="flex items-center justify-center gap-1.5 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.45)] px-2.5 py-1.5 text-xs font-medium text-[hsl(var(--muted-foreground))] transition hover:border-[hsl(var(--primary)/0.4)] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] cursor-pointer"
          :class="collapsed ? 'h-9 w-10 px-0' : 'flex-1'"
          :title="theme === 'dark' ? '切换浅色模式' : '切换深色模式'"
          @click="toggleTheme"
        >
          <Moon v-if="theme === 'dark'" :size="15" class="flex-shrink-0 text-[hsl(var(--primary))]" />
          <Sun v-else :size="15" class="flex-shrink-0 text-amber-500" />
          <span v-if="!collapsed">{{ theme === 'dark' ? '深色' : '浅色' }}</span>
        </button>
      </div>

      <!-- User + Version card (pure display, no external GitHub redirect) -->
      <div
        class="flex items-center gap-2.5 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.4)] p-2"
        :class="collapsed ? 'flex-col justify-center' : 'justify-between'"
      >
        <div class="flex min-w-0 items-center gap-2.5">
          <div
            class="mp-gradient-btn flex h-8 w-8 flex-shrink-0 items-center justify-center rounded-lg text-xs font-bold text-[hsl(var(--primary-foreground))]"
            :title="`${userName} · ${versionText}`"
          >
            {{ userInitial }}
          </div>
          <div v-if="!collapsed" class="min-w-0 leading-tight">
            <div class="truncate text-xs font-semibold text-[hsl(var(--foreground))]">{{ userName }}</div>
            <div class="truncate text-[10.5px] font-medium text-[hsl(var(--muted-foreground))]">{{ versionText }}</div>
          </div>
        </div>

        <button
          type="button"
          class="flex h-8 w-8 flex-shrink-0 items-center justify-center rounded-lg text-[hsl(var(--muted-foreground))] transition hover:bg-rose-500/15 hover:text-rose-500 cursor-pointer"
          :title="`退出登录 (${userName})`"
          @click="handleLogout"
        >
          <LogOut :size="15" />
        </button>
      </div>
    </div>
  </aside>
</template>
