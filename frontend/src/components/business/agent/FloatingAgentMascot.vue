<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { useRoute } from 'vue-router'
import { useAgentDrawer } from '@/composables/useAgentDrawer'
import { useAuthStore } from '@/stores/auth'
import { TASK_READ } from '@/constants/permissions'
import { hasPermission } from '@/lib/permission'

const STORAGE_KEY = 'cloudautostrm_agent_mascot_pos_v1'
const MASCOT_WIDTH = 86
const MASCOT_HEIGHT = 44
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
  const maxX = Math.max(EDGE_PADDING, window.innerWidth - MASCOT_WIDTH - EDGE_PADDING)
  const maxY = Math.max(EDGE_PADDING + 56, window.innerHeight - MASCOT_HEIGHT - EDGE_PADDING)
  return {
    x: Math.min(maxX, Math.max(EDGE_PADDING, Math.round(x))),
    y: Math.min(maxY, Math.max(EDGE_PADDING + 56, Math.round(y))),
  }
}

function defaultPos(): { x: number; y: number } {
  // 默认位于右侧中下方，巧妙避开首页右下角「自定义首页」按钮
  const isMobile = window.innerWidth < 768
  const bottomOffset = isMobile ? 148 : 96
  return clampPos(window.innerWidth - MASCOT_WIDTH - 20, window.innerHeight - MASCOT_HEIGHT - bottomOffset)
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
        class="pointer-events-none absolute right-[calc(100%+10px)] top-1/2 -translate-y-1/2 whitespace-nowrap rounded-full border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--card)/0.94)] px-3 py-1 text-[11.5px] font-medium text-[hsl(var(--foreground))] shadow-[0_8px_20px_-6px_rgba(24,24,27,0.14)] backdrop-blur-xl"
      >
        {{ drawerOpen ? '收起 AI 助手' : 'AI 智能体 · 拖动可换位' }}
      </div>

      <!-- 方案 B：极简液态玻璃胶囊（线框小机器人 + AI 字标 + 翡翠呼吸点，100% 识别且融入暖石白/黑曜石主题） -->
      <div
        class="mascot-body relative flex h-11 items-center gap-2 rounded-full border px-3.5 backdrop-blur-xl transition-all duration-200"
        :class="[
          drawerOpen
            ? 'border-[hsl(var(--primary)/0.5)] bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))] shadow-[0_12px_28px_-8px_hsl(var(--primary)/0.45)] scale-105'
            : 'border-[hsl(var(--border)/0.95)] bg-white/92 text-[#232226] shadow-[0_10px_26px_-8px_rgba(24,24,27,0.16),0_2px_6px_rgba(24,24,27,0.05),inset_0_1px_0_rgba(255,255,255,0.95)] hover:scale-[1.06] hover:border-[hsl(var(--primary)/0.45)] hover:shadow-[0_14px_30px_-8px_hsl(var(--primary)/0.22),0_3px_8px_rgba(24,24,27,0.08)] dark:border-amber-200/25 dark:bg-[#19181c]/92 dark:text-[#f4f1ea] dark:shadow-[0_12px_28px_-6px_rgba(0,0,0,0.65),inset_0_1px_0_rgba(255,255,255,0.08)] dark:hover:border-amber-300/50',
          dragging ? 'scale-105 !animate-none' : 'mascot-float',
        ]"
      >
        <!-- 极简线框小机器人 SVG（香槟金天线/微笑 + 轻眨眼） -->
        <svg viewBox="0 0 24 24" class="pointer-events-none h-5 w-5 shrink-0" fill="none">
          <line
            x1="12"
            y1="3"
            x2="12"
            y2="6.2"
            :stroke="drawerOpen ? 'currentColor' : 'var(--agent-accent, #b9832f)'"
            stroke-width="1.8"
            stroke-linecap="round"
          />
          <circle
            cx="12"
            cy="2.6"
            r="1.2"
            :fill="drawerOpen ? 'currentColor' : 'var(--agent-accent-bright, #c8943e)'"
          />
          <path
            d="M2.2 11.5v2.5M21.8 11.5v2.5"
            :stroke="drawerOpen ? 'currentColor' : 'var(--agent-accent, #b9832f)'"
            stroke-width="1.8"
            stroke-linecap="round"
          />
          <rect
            x="4"
            y="6.5"
            width="16"
            height="12.5"
            rx="4.5"
            stroke="currentColor"
            stroke-width="1.75"
            :fill="drawerOpen ? 'none' : 'var(--agent-head-fill, #ffffff)'"
          />
          <circle cx="9.2" cy="12.4" r="1.35" fill="currentColor" class="mascot-eye-blink" />
          <circle cx="14.8" cy="12.4" r="1.35" fill="currentColor" class="mascot-eye-blink" />
          <path
            d="M9.6 15.6c.8.8 4 .8 4.8 0"
            :stroke="drawerOpen ? 'currentColor' : 'var(--agent-accent, #b9832f)'"
            stroke-width="1.4"
            stroke-linecap="round"
          />
        </svg>

        <span class="pointer-events-none text-xs font-semibold tracking-wide">AI</span>
        <span
          class="pointer-events-none h-2 w-2 shrink-0 rounded-full bg-emerald-500 shadow-[0_0_6px_rgba(16,185,129,0.55)] dark:bg-emerald-400"
        />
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
    transform: translateY(-2.5px);
  }
}

@keyframes mascotBlink {
  0%, 92%, 100% {
    transform: scaleY(1);
  }
  96% {
    transform: scaleY(0.15);
  }
}

.mascot-float {
  animation: mascotFloat 4.2s ease-in-out infinite;
}

.mascot-eye-blink {
  transform-box: fill-box;
  transform-origin: center;
  animation: mascotBlink 4.6s ease-in-out infinite;
}

.mascot-body {
  --agent-accent: #b9832f;
  --agent-accent-bright: #c8943e;
  --agent-head-fill: #ffffff;
}

:global(.dark) .mascot-body {
  --agent-accent: #e5b869;
  --agent-accent-bright: #f5d89e;
  --agent-head-fill: rgba(255, 255, 255, 0.04);
}
</style>
