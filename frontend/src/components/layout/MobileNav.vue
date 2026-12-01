<script setup lang="ts">
import { computed, ref, onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { X } from 'lucide-vue-next'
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

const navItems = computed(() => filterVisibleNavItems(userPermissions.value))

const activeDrawerGroup = computed<AppNavItem | null>(() => {
  if (!activeDrawerGroupId.value) return null
  return navItems.value.find((g) => g.id === activeDrawerGroupId.value) || null
})

function handleTopClick(item: AppNavItem) {
  if (item.path) {
    activeDrawerGroupId.value = null
    router.push(item.path)
    return
  }
  const children = item.children || []
  if (children.length === 1 && children[0].path) {
    activeDrawerGroupId.value = null
    router.push(children[0].path)
    return
  }
  activeDrawerGroupId.value = activeDrawerGroupId.value === item.id ? null : item.id
}

function navigateChild(path?: string) {
  if (!path) return
  activeDrawerGroupId.value = null
  router.push(path)
}
</script>

<template>
  <!-- Bottom drawer for sub-navigation (no horizontal overflow at 375px) -->
  <div
    v-if="activeDrawerGroup"
    class="fixed inset-0 z-40 bg-black/50 backdrop-blur-xs md:hidden"
    @click="activeDrawerGroupId = null"
  />
  <div
    v-if="activeDrawerGroup"
    class="fixed inset-x-3 bottom-[70px] z-50 rounded-2xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--card)/0.95)] p-4 shadow-2xl backdrop-blur-2xl md:hidden"
  >
    <div class="mb-3 flex items-center justify-between">
      <div class="flex items-center gap-2 text-sm font-semibold text-[hsl(var(--foreground))]">
        <span class="mp-icon-badge h-7 w-7">
          <component :is="activeDrawerGroup.icon" :size="15" />
        </span>
        <span>{{ activeDrawerGroup.label }}</span>
      </div>
      <button
        type="button"
        class="rounded-xl p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))]"
        @click="activeDrawerGroupId = null"
      >
        <X :size="17" />
      </button>
    </div>
    <div class="grid grid-cols-2 gap-2">
      <button
        v-for="(child, idx) in activeDrawerGroup.children"
        :key="child.id"
        :data-tour="child.tour"
        type="button"
        class="flex items-center gap-2.5 rounded-xl border px-3 py-2.5 text-left text-xs font-medium transition-all"
        :class="[
          isNavPathActive(route.path, child.path)
            ? 'mp-gradient-btn border-transparent text-[hsl(var(--primary-foreground))] font-semibold'
            : 'border-[hsl(var(--border)/0.8)] bg-[hsl(var(--background)/0.75)] text-[hsl(var(--foreground))] hover:bg-[hsl(var(--accent))]',
          (activeDrawerGroup.children?.length || 0) % 2 === 1 && idx === (activeDrawerGroup.children?.length || 0) - 1
            ? 'col-span-2'
            : '',
        ]"
        @click="navigateChild(child.path)"
      >
        <component :is="child.icon" :size="16" class="flex-shrink-0" />
        <span class="truncate">{{ child.label }}</span>
      </button>
    </div>
  </div>

  <!-- Fixed 6-item floating glass bottom bar -->
  <nav
    class="fixed inset-x-2 bottom-2 z-40 grid rounded-2xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--card)/0.88)] px-1 shadow-xl backdrop-blur-2xl md:hidden"
    :style="{ height: '58px', gridTemplateColumns: `repeat(${Math.max(1, navItems.length)}, minmax(0, 1fr))` }"
  >
    <button
      v-for="item in navItems"
      :key="item.id"
      :data-tour="item.tour"
      type="button"
      class="flex min-w-0 flex-col items-center justify-center gap-0.5 py-1 transition-all"
      :class="
        activeDrawerGroupId === item.id || isNavGroupActive(route.path, item)
          ? 'text-[hsl(var(--primary))]'
          : 'text-[hsl(var(--muted-foreground))]'
      "
      @click="handleTopClick(item)"
    >
      <span
        class="flex h-7 w-10 items-center justify-center rounded-xl transition-all"
        :class="
          activeDrawerGroupId === item.id || isNavGroupActive(route.path, item)
            ? 'mp-gradient-btn text-[hsl(var(--primary-foreground))]'
            : ''
        "
      >
        <component :is="item.icon" :size="17" />
      </span>
      <span class="truncate text-[10px] font-medium">{{ item.mobileLabel }}</span>
    </button>
  </nav>
</template>
