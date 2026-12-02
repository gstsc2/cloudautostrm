<script setup lang="ts">
import { computed, ref, onMounted, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Command, X } from 'lucide-vue-next'
import {
  filterVisibleNavItems,
  isNavGroupActive,
  isNavPathActive,
  type AppNavItem,
} from '@/constants/navigation'

const route = useRoute()
const router = useRouter()

const userPermissions = ref<string[]>([])
const activeDrawerGroupId = ref<string | null>(null)

async function loadAuthInfo() {
  try {
    const { useAuthStore } = await import('@/stores/auth')
    const authStore = useAuthStore()
    if (authStore.user) userPermissions.value = authStore.permissions
  } catch {
    // auth store not available
  }
}

onMounted(() => {
  loadAuthInfo()
})

watch(
  () => route.fullPath,
  () => {
    activeDrawerGroupId.value = null
  },
)

const navItems = computed(() => filterVisibleNavItems(userPermissions.value))

const activeDrawerGroup = computed<AppNavItem | null>(() => {
  if (!activeDrawerGroupId.value) return null
  return navItems.value.find((g) => g.id === activeDrawerGroupId.value) || null
})

function isItemExpanded(item: AppNavItem): boolean {
  if (activeDrawerGroupId.value) {
    return activeDrawerGroupId.value === item.id
  }
  return isNavGroupActive(route.path, item)
}

function handleTopClick(item: AppNavItem) {
  if (item.path) {
    activeDrawerGroupId.value = null
    void router.push(item.path)
    return
  }
  const children = item.children || []
  if (children.length === 1 && children[0].path) {
    activeDrawerGroupId.value = null
    void router.push(children[0].path)
    return
  }
  activeDrawerGroupId.value = activeDrawerGroupId.value === item.id ? null : item.id
}

function navigateChild(path?: string) {
  if (!path) return
  activeDrawerGroupId.value = null
  void router.push(path)
}

function openQuickJump() {
  activeDrawerGroupId.value = null
  window.dispatchEvent(new CustomEvent('cloudautostrm:open-command-palette'))
}
</script>

<template>
  <!-- Backdrop dim when glass sub-menu is open -->
  <div
    v-if="activeDrawerGroup"
    class="fixed inset-0 z-40 bg-black/42 backdrop-blur-[3px] transition-opacity md:hidden"
    @click="activeDrawerGroupId = null"
  />

  <!-- Unified Frosted Glass Sub-Menu Sheet (shares identical blur, 1px rim & 15% top specular highlight with dock) -->
  <div
    v-if="activeDrawerGroup"
    class="glass-dock-sheet fixed inset-x-3 z-50 rounded-[24px] p-3.5 md:hidden"
    style="bottom: calc(78px + env(safe-area-inset-bottom, 0px))"
  >
    <div class="mb-2.5 flex items-center justify-between px-1">
      <div class="flex items-center gap-2 text-[13px] font-semibold text-[hsl(var(--foreground))]">
        <span class="flex h-7 w-7 items-center justify-center rounded-full bg-[hsl(var(--foreground)/0.08)] text-[hsl(var(--foreground))]">
          <component :is="activeDrawerGroup.icon" :size="15" />
        </span>
        <span>{{ activeDrawerGroup.label }}</span>
      </div>
      <div class="flex items-center gap-1.5">
        <button
          type="button"
          class="inline-flex h-7 items-center gap-1 rounded-full border border-[var(--mobile-glass-border)] bg-[hsl(var(--foreground)/0.06)] px-2.5 text-[11px] font-medium text-[hsl(var(--foreground)/0.85)] active:scale-95 transition cursor-pointer"
          @click="openQuickJump"
        >
          <Command :size="12" />
          <span>直达</span>
        </button>
        <button
          type="button"
          class="flex h-7 w-7 items-center justify-center rounded-full text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--foreground)/0.08)] cursor-pointer"
          aria-label="关闭菜单"
          @click="activeDrawerGroupId = null"
        >
          <X :size="15" />
        </button>
      </div>
    </div>

    <div class="flex flex-col gap-1">
      <button
        v-for="child in activeDrawerGroup.children"
        :key="child.id"
        :data-tour="child.tour"
        type="button"
        class="flex min-h-[44px] w-full items-center gap-3 rounded-2xl px-3.5 py-2.5 text-left text-[13.5px] font-medium transition-all active:scale-[0.985] cursor-pointer"
        :class="
          isNavPathActive(route.path, child.path)
            ? 'glass-dock-pill-active font-semibold'
            : 'text-[hsl(var(--foreground)/0.92)] hover:bg-[hsl(var(--foreground)/0.07)]'
        "
        @click="navigateChild(child.path)"
      >
        <component :is="child.icon" :size="17" class="shrink-0" />
        <span class="flex-1 truncate">{{ child.label }}</span>
      </button>
    </div>
  </div>

  <!-- Floating Frosted Glass Elastic Capsule Dock (Active tab expands smoothly with icon+label, inactive stay crisp icons) -->
  <nav
    class="glass-dock fixed inset-x-3 z-40 flex h-[60px] items-center justify-between gap-1 rounded-full px-2 md:hidden"
    style="bottom: max(0.7rem, env(safe-area-inset-bottom, 0px))"
    aria-label="移动端底部导航"
  >
    <button
      v-for="item in navItems"
      :key="item.id"
      :data-tour="item.tour"
      type="button"
      :aria-label="item.label"
      class="relative flex h-[44px] items-center justify-center rounded-full transition-all duration-300 ease-[cubic-bezier(0.22,1,0.36,1)] active:scale-95 cursor-pointer"
      :class="
        isItemExpanded(item)
          ? 'glass-dock-pill-active flex-1 max-w-[132px] gap-1.5 px-3.5 font-semibold'
          : 'w-[44px] shrink-0 text-[hsl(var(--foreground)/0.72)] hover:bg-[hsl(var(--foreground)/0.07)] hover:text-[hsl(var(--foreground))]'
      "
      @click="handleTopClick(item)"
    >
      <component :is="item.icon" :size="18" class="shrink-0 transition-transform duration-200" />
      <span
        v-if="isItemExpanded(item)"
        class="truncate text-[12.5px] leading-none tracking-[-0.01em]"
      >
        {{ item.mobileLabel }}
      </span>
    </button>
  </nav>
</template>
