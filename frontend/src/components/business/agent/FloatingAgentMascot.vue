<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { useRoute } from 'vue-router'
import { useAgentDrawer } from '@/composables/useAgentDrawer'
import { useAuthStore } from '@/stores/auth'
import { TASK_READ } from '@/constants/permissions'
import { hasPermission } from '@/lib/permission'

const STORAGE_KEY = 'cloudautostrm_agent_mascot_pos_v1'
const MASCOT_SIZE = 54
const EDGE_PADDING = 12
const DRAG_THRESHOLD_PX = 6

const route = useRoute()
const authStore = useAuthStore()
const { drawerOpen, hasForeignOverlay, toggleDrawer } = useAgentDrawer()

const visible = computed(() => {
  if (!authStore.user) return false
  if (!hasPermission(TASK_READ, authStore.permissions)) return false
  if (route.path === '/agent' || route.path === '/login') return false
  // 业务抽屉/弹窗（如编辑追剧任务）或 Agent 抽屉本身打开时，自动隐身避让，防止悬停遮挡与误点重叠
  if (drawerOpen.value || hasForeignOverlay.value) return false
  return true
})

const pos = reactive({ x: 0, y: 0 })
const initialized = ref(false)
const dragging = ref(false)
const hovered = ref(false)

let pointerId: number | null = null
let startClientX = 0
let startClientY = 0
let startX = 0
let startY = 0
let movedEnough = false

function clampPos(x: number, y: number): { x: number; y: number } {
  const maxX = Math.max(EDGE_PADDING, window.innerWidth - MASCOT_SIZE - EDGE_PADDING)
  const maxY = Math.max(EDGE_PADDING + 56, window.innerHeight - MASCOT_SIZE - EDGE_PADDING)
  return {
    x: Math.min(maxX, Math.max(EDGE_PADDING, Math.round(x))),
    y: Math.min(maxY, Math.max(EDGE_PADDING + 56, Math.round(y))),
  }
}

function defaultPos(): { x: number; y: number } {
  // 默认位于右侧中下方，巧妙避开首页右下角「自定义首页」按钮
  const isMobile = window.innerWidth < 768
  const bottomOffset = isMobile ? 148 : 96
  return clampPos(window.innerWidth - MASCOT_SIZE - 20, window.innerHeight - MASCOT_SIZE - bottomOffset)
}

function loadSavedPos() {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY)
    if (raw) {
      const parsed = JSON.parse(raw)
      if (parsed && Number.isFinite(Number(parsed.x)) && Number.isFinite(Number(parsed.y))) {
        const clamped = clampPos(Number(parsed.x), Number(parsed.y))
        pos.x = clamped.x
        pos.y = clamped.y
        initialized.value = true
        return
      }
    }
  } catch {
    // ignore storage parse error
  }
  const def = defaultPos()
  pos.x = def.x
  pos.y = def.y
  initialized.value = true
}

function savePos() {
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify({ x: pos.x, y: pos.y }))
  } catch {
    // ignore quota error
  }
}

function onPointerDown(e: PointerEvent) {
  if (e.button !== 0 && e.pointerType === 'mouse') return
  const el = e.currentTarget as HTMLElement | null
  pointerId = e.pointerId
  startClientX = e.clientX
  startClientY = e.clientY
  startX = pos.x
  startY = pos.y
  movedEnough = false
  dragging.value = true
  try {
    el?.setPointerCapture(e.pointerId)
  } catch {
    // ignore capture error
  }
}

function onPointerMove(e: PointerEvent) {
  if (!dragging.value || pointerId !== e.pointerId) return
  const dx = e.clientX - startClientX
  const dy = e.clientY - startClientY
  if (!movedEnough && Math.hypot(dx, dy) >= DRAG_THRESHOLD_PX) {
    movedEnough = true
  }
  if (movedEnough) {
    const clamped = clampPos(startX + dx, startY + dy)
    pos.x = clamped.x
    pos.y = clamped.y
  }
}

function onPointerUp(e: PointerEvent) {
  if (!dragging.value || pointerId !== e.pointerId) return
  const el = e.currentTarget as HTMLElement | null
  try {
    el?.releasePointerCapture(e.pointerId)
  } catch {
    // ignore
  }
  dragging.value = false
  pointerId = null
  if (movedEnough) {
    savePos()
  } else {
    toggleDrawer()
  }
}

function handleResize() {
  if (!initialized.value) return
  const clamped = clampPos(pos.x, pos.y)
  pos.x = clamped.x
  pos.y = clamped.y
}

onMounted(() => {
  loadSavedPos()
  window.addEventListener('resize', handleResize)
})

onBeforeUnmount(() => {
  window.removeEventListener('resize', handleResize)
})
</script>

<template>
  <Teleport to="body">
    <div
      v-if="visible && initialized"
      data-agent-overlay="mascot"
      class="agent-mascot-wrap fixed z-[45] select-none touch-none"
      :class="dragging ? 'cursor-grabbing' : 'cursor-grab'"
      :style="{ left: `${pos.x}px`, top: `${pos.y}px` }"
      role="button"
      tabindex="0"
      aria-label="AI 智能体助手（可拖拽移动，点击打开）"
      @pointerdown="onPointerDown"
      @pointermove="onPointerMove"
      @pointerup="onPointerUp"
      @pointercancel="onPointerUp"
      @mouseenter="hovered = true"
      @mouseleave="hovered = false"
      @keydown.enter.prevent="toggleDrawer"
      @keydown.space.prevent="toggleDrawer"
    >
      <!-- 悬浮气泡提示 -->
      <div
        v-if="hovered && !dragging"
        class="pointer-events-none absolute right-[calc(100%+10px)] top-1/2 -translate-y-1/2 whitespace-nowrap rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--card)/0.96)] px-3 py-1 text-[11.5px] font-medium text-[hsl(var(--foreground))] shadow-lg backdrop-blur"
      >
        {{ drawerOpen ? '收起 AI 助手' : 'AI 智能体 · 拖动可换位' }}
      </div>

      <!-- 卡通悬浮机器人本体 -->
      <div
        class="mascot-body relative flex h-[54px] w-[54px] items-center justify-center rounded-full border-2 shadow-[0_12px_28px_-6px_rgba(245,158,11,0.45)] transition-transform duration-200"
        :class="[
          drawerOpen
            ? 'border-amber-400 bg-gradient-to-br from-amber-500 via-orange-500 to-rose-500 scale-105'
            : 'border-amber-300/80 bg-gradient-to-br from-[#1f2433] via-[#262d42] to-[#1a1f2e] hover:scale-105',
          dragging ? 'scale-110 !animate-none' : 'mascot-float',
        ]"
      >
        <!-- 精致矢量小机器人 SVG -->
        <svg viewBox="0 0 64 64" class="pointer-events-none h-10 w-10 drop-shadow-sm" fill="none">
          <!-- 天线 -->
          <line x1="32" y1="7" x2="32" y2="15" stroke="#FBBF24" stroke-width="3" stroke-linecap="round" />
          <circle cx="32" cy="6" r="3.5" fill="#FDE047" class="mascot-antenna-pulse" />
          <!-- 头部外壳 -->
          <rect x="13" y="15" width="38" height="28" rx="13" fill="#F8FAFC" stroke="#F59E0B" stroke-width="2.2" />
          <!-- 双耳 -->
          <rect x="8.5" y="24" width="4.5" height="10" rx="2.25" fill="#F59E0B" />
          <rect x="51" y="24" width="4.5" height="10" rx="2.25" fill="#F59E0B" />
          <!-- 电子面罩 -->
          <rect x="18" y="20" width="28" height="16" rx="7.5" fill="#0F172A" />
          <!-- 灵动双眼 -->
          <circle cx="26" cy="28" r="3" fill="#38BDF8" />
          <circle cx="38" cy="28" r="3" fill="#38BDF8" />
          <circle cx="27" cy="27" r="1" fill="#E0F2FE" />
          <circle cx="39" cy="27" r="1" fill="#E0F2FE" />
          <!-- 微笑弧线 -->
          <path d="M27.5 33.5C29 35.2 35 35.2 36.5 33.5" stroke="#FBBF24" stroke-width="2" stroke-linecap="round" />
          <!-- 圆润身体与光环 -->
          <path d="M20 45C20 42.5 24 41.5 32 41.5C40 41.5 44 42.5 44 45L42 54C41.5 56.5 39 58 32 58C25 58 22.5 56.5 22 54L20 45Z" fill="#E2E8F0" stroke="#F59E0B" stroke-width="2" />
          <circle cx="32" cy="49.5" r="2.8" fill="#F59E0B" />
        </svg>

        <!-- 在线呼吸绿点 -->
        <span class="pointer-events-none absolute -top-0.5 -right-0.5 flex h-3.5 w-3.5">
          <span class="absolute inline-flex h-full w-full animate-ping rounded-full bg-emerald-400 opacity-75" />
          <span class="relative inline-flex h-3.5 w-3.5 rounded-full border-2 border-[#1f2433] bg-emerald-400" />
        </span>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
@keyframes mascotFloat {
  0%, 100% {
    transform: translateY(0px);
  }
  50% {
    transform: translateY(-4px);
  }
}

.mascot-float {
  animation: mascotFloat 3.4s ease-in-out infinite;
}
</style>
