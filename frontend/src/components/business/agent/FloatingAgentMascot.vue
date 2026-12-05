<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { fetchAgentSettings } from '@/api/aiAgent'
import { useAgentDrawer } from '@/composables/useAgentDrawer'
import { useAuthStore } from '@/stores/auth'
import { TASK_READ } from '@/constants/permissions'
import { hasPermission } from '@/lib/permission'

const STORAGE_KEY = 'cloudautostrm_agent_mascot_pos_v1'
const MASCOT_WIDTH = 64
const MASCOT_HEIGHT = 72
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
const aiAvailability = ref<'unknown' | 'ready' | 'unconfigured'>('unknown')
const aiModelName = ref('')
let aiStatusFetching = false

async function refreshAiAvailability() {
  if (aiStatusFetching) return
  if (!authStore.user || !hasPermission(TASK_READ, authStore.permissions)) return
  aiStatusFetching = true
  try {
    const cfg = await fetchAgentSettings()
    aiAvailability.value = cfg.enabled && cfg.available ? 'ready' : 'unconfigured'
    aiModelName.value = cfg.effective_model || ''
  } catch {
    // 静默忽略网络探测异常，避免全局悬浮控件产生干扰弹窗
  } finally {
    aiStatusFetching = false
  }
}

const mascotAriaLabel = computed(() => {
  if (aiAvailability.value === 'ready') {
    const modelTip = aiModelName.value ? `（${aiModelName.value}）` : ''
    return `AI 智能体已就绪${modelTip} · 点击打开，可拖拽移动`
  }
  if (aiAvailability.value === 'unconfigured') {
    return 'AI 智能体未配置或已停用 · 点击查看配置，可拖拽移动'
  }
  return 'AI 智能体助手（可拖拽移动，点击打开）'
})

const statusDotClass = computed(() => {
  if (drawerOpen.value) {
    return aiAvailability.value === 'unconfigured'
      ? 'bg-amber-200 shadow-[0_0_6px_rgba(253,230,138,0.85)]'
      : 'bg-emerald-200 shadow-[0_0_6px_rgba(167,243,208,0.85)]'
  }
  if (aiAvailability.value === 'ready') {
    return 'bg-emerald-500 shadow-[0_0_6px_rgba(16,185,129,0.55)] dark:bg-emerald-400'
  }
  if (aiAvailability.value === 'unconfigured') {
    return 'bg-amber-400 shadow-[0_0_6px_rgba(251,191,36,0.5)] dark:bg-amber-300'
  }
  return 'bg-zinc-400/80 dark:bg-zinc-500'
})

watch(
  () => Boolean(authStore.user && hasPermission(TASK_READ, authStore.permissions)),
  (canUse) => {
    if (canUse && aiAvailability.value === 'unknown') {
      void refreshAiAvailability()
    }
  },
  { immediate: true },
)

watch(drawerOpen, (isOpen, wasOpen) => {
  if (wasOpen && !isOpen) {
    void refreshAiAvailability()
  }
})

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
      :title="mascotAriaLabel"
      :aria-label="mascotAriaLabel"
      @pointerdown="onPointerDown"
      @pointermove="onPointerMove"
      @pointerup="onPointerUp"
      @pointercancel="onPointerUp"
      @keydown.enter.prevent="toggleDrawer"
      @keydown.space.prevent="toggleDrawer"
    >
      <!-- 方案 C 放大版：独立桌面人形手办 + 液态玻璃 AI 底座铭牌 -->
      <div
        class="agent-mascot-figure relative inline-flex flex-col items-center transition-transform duration-200"
        :class="[
          drawerOpen ? 'is-open scale-105' : 'hover:scale-[1.06]',
          dragging ? 'scale-105 !animate-none' : 'mascot-float',
        ]"
      >
        <!-- 人形态精工小机器人（48×54px，头/耳麦/躯干/手臂/双腿完整比例） -->
        <svg
          viewBox="0 0 36 42"
          class="mascot-svg pointer-events-none relative z-10 -mb-2 h-[54px] w-[48px] shrink-0"
          fill="none"
        >
          <!-- 顶部四芒星信号源 -->
          <path
            d="M18 1.2l.75 1.75 1.75.75-1.75.75-.75 1.75-.75-1.75-1.75-.75 1.75-.75.75-1.75Z"
            class="mascot-accent-fill"
          />
          <!-- 耳机头箍与侧耳传感器 -->
          <path
            d="M8.6 11.4a9.4 9.4 0 0 1 18.8 0"
            class="mascot-accent-stroke"
            stroke-width="1.4"
            stroke-linecap="round"
            opacity="0.85"
          />
          <path
            d="M7.5 10.6v3.2M28.5 10.6v3.2"
            class="mascot-accent-stroke"
            stroke-width="1.8"
            stroke-linecap="round"
          />
          <!-- 头部外轮廓 -->
          <rect
            x="9.4"
            y="6.8"
            width="17.2"
            height="11.2"
            rx="5.2"
            class="mascot-shell"
            stroke-width="1.5"
          />
          <!-- 熏黑玻璃护目面罩 -->
          <rect
            x="11.6"
            y="9.2"
            width="12.8"
            height="6"
            rx="3"
            class="mascot-visor"
            stroke-width="0.9"
          />
          <!-- 双脉冲光瞳 -->
          <rect x="14.1" y="10.9" width="2" height="2.6" rx="1" class="mascot-eye mascot-eye-blink" />
          <rect x="19.9" y="10.9" width="2" height="2.6" rx="1" class="mascot-eye mascot-eye-blink" />
          <!-- 颈部连接环 -->
          <line x1="18" y1="18.1" x2="18" y2="19.6" class="mascot-accent-stroke" stroke-width="2" />
          <!-- 舒展比例躯干（上宽下微收机甲廓形） -->
          <path
            d="M11.1 21.4c0-1.1.9-2 2-2h9.8c1.1 0 2 .9 2 2l-.8 7.8c-.18 1.65-1.58 2.9-3.24 2.9h-5.72c-1.66 0-3.06-1.25-3.24-2.9l-.8-7.8Z"
            class="mascot-shell"
            stroke-width="1.5"
          />
          <!-- 胸口四芒星 AI 核心 + 机身腰线 -->
          <path
            d="M18 22.1l.72 1.55 1.55.72-1.55.72-.72 1.55-.72-1.55-1.55-.72 1.55-.72.72-1.55Z"
            class="mascot-accent-fill"
          />
          <path d="M14.8 29h6.4" class="mascot-accent-stroke" stroke-width="1.25" stroke-linecap="round" opacity="0.65" />
          <!-- 左手自然舒展，右手微扬打招呼 -->
          <path
            d="M10.8 21.4c-2.2 1.1-3.3 3.4-2.8 6.1"
            class="mascot-outline"
            stroke-width="1.6"
            stroke-linecap="round"
          />
          <path
            d="M25.2 21.4c2.1-.6 3.5-2.3 3.9-4.5"
            class="mascot-outline mascot-arm-wave"
            stroke-width="1.6"
            stroke-linecap="round"
          />
          <!-- 舒展双腿与精工足部 -->
          <path
            d="M14.6 32.1v6.2M21.4 32.1v6.2"
            class="mascot-outline"
            stroke-width="1.8"
            stroke-linecap="round"
          />
          <path
            d="M13 38.6h2.7M20.3 38.6H23"
            class="mascot-accent-stroke"
            stroke-width="1.7"
            stroke-linecap="round"
          />
        </svg>

        <!-- 液态玻璃 AI 铭牌底座 -->
        <div
          class="mascot-pedestal relative z-20 inline-flex h-[22px] items-center gap-1.5 rounded-full border px-2.5 backdrop-blur-xl transition-all duration-200"
          :class="
            drawerOpen
              ? 'border-[hsl(var(--primary)/0.55)] bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))] shadow-[0_10px_24px_-6px_hsl(var(--primary)/0.5)]'
              : 'border-[hsl(var(--border)/0.95)] bg-white/94 text-[#232226] shadow-[0_8px_20px_-6px_rgba(24,24,27,0.18),0_2px_6px_rgba(24,24,27,0.06),inset_0_1px_0_rgba(255,255,255,0.96)] dark:border-amber-200/30 dark:bg-[#19181c]/94 dark:text-[#f4f1ea] dark:shadow-[0_10px_24px_-6px_rgba(0,0,0,0.72),inset_0_1px_0_rgba(255,255,255,0.08)]'
          "
        >
          <span class="pointer-events-none text-[11px] font-bold tracking-wider leading-none">AI</span>
          <span
            class="pointer-events-none h-1.5 w-1.5 shrink-0 rounded-full transition-colors duration-200"
            :class="statusDotClass"
          />
        </div>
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
    transform: scaleY(0.16);
  }
}

@keyframes mascotArmWave {
  0%, 80%, 100% {
    transform: rotate(0deg);
  }
  86% {
    transform: rotate(-14deg);
  }
  93% {
    transform: rotate(8deg);
  }
}

.mascot-float {
  animation: mascotFloat 4s ease-in-out infinite;
}

.mascot-eye-blink {
  transform-box: fill-box;
  transform-origin: center;
  animation: mascotBlink 4.5s ease-in-out infinite;
}

.mascot-arm-wave {
  transform-box: fill-box;
  transform-origin: bottom left;
  animation: mascotArmWave 5.4s ease-in-out infinite;
}
</style>

<style>
.agent-mascot-figure {
  --mascot-stroke: #232226;
  --mascot-shell-fill: #ffffff;
  --mascot-visor-fill: #232226;
  --mascot-visor-stroke: transparent;
  --mascot-accent: #b9832f;
  --mascot-eye: #e5b869;
  --mascot-drop-shadow: drop-shadow(0 6px 12px rgba(24, 24, 27, 0.14));
}

html.dark .agent-mascot-figure {
  --mascot-stroke: #f4f1ea;
  --mascot-shell-fill: #25232b;
  --mascot-visor-fill: #121116;
  --mascot-visor-stroke: rgba(229, 184, 105, 0.45);
  --mascot-accent: #e5b869;
  --mascot-eye: #f5d48a;
  --mascot-drop-shadow: drop-shadow(0 8px 16px rgba(0, 0, 0, 0.58));
}

.agent-mascot-figure.is-open {
  --mascot-stroke: #8f631e;
  --mascot-shell-fill: #fffaf0;
  --mascot-visor-fill: #261c0b;
  --mascot-visor-stroke: rgba(185, 131, 47, 0.5);
  --mascot-accent: #c88a28;
  --mascot-eye: #fde68a;
}

html.dark .agent-mascot-figure.is-open {
  --mascot-stroke: #f8e5ba;
  --mascot-shell-fill: #2c2416;
  --mascot-visor-fill: #141009;
  --mascot-visor-stroke: rgba(253, 230, 138, 0.55);
  --mascot-accent: #f3c875;
  --mascot-eye: #fef3c7;
}

.agent-mascot-figure .mascot-svg {
  filter: var(--mascot-drop-shadow);
}

.agent-mascot-figure .mascot-shell {
  fill: var(--mascot-shell-fill);
  stroke: var(--mascot-stroke);
}

.agent-mascot-figure .mascot-outline {
  stroke: var(--mascot-stroke);
}

.agent-mascot-figure .mascot-visor {
  fill: var(--mascot-visor-fill);
  stroke: var(--mascot-visor-stroke);
}

.agent-mascot-figure .mascot-accent-stroke {
  stroke: var(--mascot-accent);
}

.agent-mascot-figure .mascot-accent-fill {
  fill: var(--mascot-accent);
}

.agent-mascot-figure .mascot-eye {
  fill: var(--mascot-eye);
}
</style>
