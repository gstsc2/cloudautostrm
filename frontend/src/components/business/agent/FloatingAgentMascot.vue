<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { Check, Palette, RotateCcw, Sparkles, X } from 'lucide-vue-next'
import { fetchAgentSettings, updateAgentSettings } from '@/api/aiAgent'
import { useAgentDrawer } from '@/composables/useAgentDrawer'
import { useAuthStore } from '@/stores/auth'
import { TASK_READ, TASK_WRITE } from '@/constants/permissions'
import { hasPermission } from '@/lib/permission'
import {
  clampMascotMobileSize,
  clampMascotSize,
  DEFAULT_MASCOT_MOBILE_SIZE,
  DEFAULT_MASCOT_SIZE,
  DEFAULT_MASCOT_SKIN_ID,
  MASCOT_CATEGORIES,
  MASCOT_MOBILE_SIZE_MAX,
  MASCOT_MOBILE_SIZE_MIN,
  MASCOT_MOBILE_SIZE_STORAGE_KEY,
  MASCOT_SIZE_MAX,
  MASCOT_SIZE_MIN,
  MASCOT_SIZE_STEP,
  MASCOT_SIZE_STORAGE_KEY,
  MASCOT_SKIN_STORAGE_KEY,
  MASCOT_SKINS,
  resolveMascotSkin,
  type MascotCategory,
} from '@/constants/agentMascot'

const STORAGE_KEY = 'cloudautostrm_agent_mascot_pos_v1'
const EDGE_PADDING = 12
const DRAG_THRESHOLD_PX = 6

const DESKTOP_SIZE_PRESETS = [
  { label: '精致小', value: 84 },
  { label: '标准中', value: 112 },
  { label: '醒目大', value: 132 },
  { label: '超大', value: 152 },
]

const MOBILE_SIZE_PRESETS = [
  { label: '迷你', value: 48 },
  { label: '小巧', value: 64 },
  { label: '标准', value: 84 },
  { label: '醒目', value: 104 },
]

const route = useRoute()
const authStore = useAuthStore()
const {
  drawerOpen,
  mascotCustomizerOpen,
  hasForeignOverlay,
  toggleDrawer,
  openMascotCustomizer,
  closeMascotCustomizer,
} = useAgentDrawer()

function loadSavedSkinId(): string {
  try {
    const raw = window.localStorage.getItem(MASCOT_SKIN_STORAGE_KEY)
    if (raw && MASCOT_SKINS.some((item) => item.id === raw)) return raw
  } catch {
    // ignore storage read error
  }
  return DEFAULT_MASCOT_SKIN_ID
}

function loadSavedSize(): number {
  try {
    const raw = window.localStorage.getItem(MASCOT_SIZE_STORAGE_KEY)
    if (raw !== null) {
      return clampMascotSize(Number(raw))
    }
  } catch {
    // ignore storage read error
  }
  return DEFAULT_MASCOT_SIZE
}

function loadSavedMobileSize(): number {
  try {
    const raw = window.localStorage.getItem(MASCOT_MOBILE_SIZE_STORAGE_KEY)
    if (raw !== null) {
      return clampMascotMobileSize(Number(raw))
    }
  } catch {
    // ignore storage read error
  }
  return DEFAULT_MASCOT_MOBILE_SIZE
}

const activeSkinId = ref<string>(loadSavedSkinId())
const mascotSize = ref<number>(loadSavedSize())
const mascotMobileSize = ref<number>(loadSavedMobileSize())
const selectedCategory = ref<'all' | MascotCategory>('all')
const isMobileViewport = ref<boolean>(typeof window !== 'undefined' ? window.innerWidth < 768 : false)

const activeSkin = computed(() => resolveMascotSkin(activeSkinId.value))
const activeSizePresets = computed(() => (isMobileViewport.value ? MOBILE_SIZE_PRESETS : DESKTOP_SIZE_PRESETS))
const activeSizeMin = computed(() => (isMobileViewport.value ? MASCOT_MOBILE_SIZE_MIN : MASCOT_SIZE_MIN))
const activeSizeMax = computed(() => (isMobileViewport.value ? MASCOT_MOBILE_SIZE_MAX : MASCOT_SIZE_MAX))
const activeSize = computed<number>({
  get: () => (isMobileViewport.value ? mascotMobileSize.value : mascotSize.value),
  set: (val: number) => {
    if (isMobileViewport.value) {
      mascotMobileSize.value = clampMascotMobileSize(val)
    } else {
      mascotSize.value = clampMascotSize(val)
    }
  },
})
const mascotHeight = computed(() => (isMobileViewport.value ? mascotMobileSize.value : mascotSize.value))
const mascotWidth = computed(() => Math.max(36, Math.round(mascotHeight.value * activeSkin.value.aspectRatio)))

const categoryCounts = computed<Record<'all' | MascotCategory, number>>(() => {
  const counts: Record<'all' | MascotCategory, number> = {
    all: MASCOT_SKINS.length,
    anime: 0,
    cartoon: 0,
    card: 0,
    pet: 0,
  }
  for (const skin of MASCOT_SKINS) {
    counts[skin.category] += 1
  }
  return counts
})

const filteredSkins = computed(() => {
  if (selectedCategory.value === 'all') return MASCOT_SKINS
  return MASCOT_SKINS.filter((item) => item.category === selectedCategory.value)
})

const canShowMascotControl = computed(() => {
  if (!authStore.user) return false
  return hasPermission(TASK_READ, authStore.permissions)
})
const canPersistMascotToServer = computed(() => {
  if (!authStore.user) return false
  return hasPermission(TASK_WRITE, authStore.permissions)
})

const visible = computed(() => {
  if (!canShowMascotControl.value) return false
  if (route.path === '/agent' || route.path === '/login') return false
  // 业务抽屉/弹窗（如编辑追剧任务）或 Agent 抽屉本身打开时，自动隐身避让，防止悬停遮挡与误点重叠
  if (drawerOpen.value || hasForeignOverlay.value) return false
  return true
})

const customizerVisible = computed(() => canShowMascotControl.value && mascotCustomizerOpen.value)

const pos = reactive({ x: 0, y: 0 })
const initialized = ref(false)
const dragging = ref(false)
const aiAvailability = ref<'unknown' | 'ready' | 'unconfigured'>('unknown')
const aiModelName = ref('')
let aiStatusFetching = false
let applyingRemote = false
let syncTimer: number | null = null

function scheduleServerAppearanceSync() {
  if (applyingRemote || !canPersistMascotToServer.value) return
  if (syncTimer !== null) {
    window.clearTimeout(syncTimer)
  }
  syncTimer = window.setTimeout(() => {
    syncTimer = null
    void updateAgentSettings({
      mascot_skin: activeSkinId.value,
      mascot_size: mascotSize.value,
      mascot_mobile_size: mascotMobileSize.value,
    }).catch(() => {
      // 本地 localStorage 已落盘，网络波动静默忽略避免干扰操作
    })
  }, 350)
}

async function refreshAiAvailability() {
  if (aiStatusFetching) return
  if (!canShowMascotControl.value) return
  aiStatusFetching = true
  try {
    const cfg = await fetchAgentSettings()
    aiAvailability.value = cfg.enabled && cfg.available ? 'ready' : 'unconfigured'
    aiModelName.value = cfg.effective_model || ''

    // v2.50.1: 跨端同步看板娘形象与桌面/手机双尺寸；若服务端首次为空且本机曾自定义过，自动回填服务端一次
    const remoteSkin = String(cfg.mascot_skin || '').trim()
    const hasValidRemoteSkin = Boolean(remoteSkin && MASCOT_SKINS.some((item) => item.id === remoteSkin))
    const remoteDesktopSize =
      typeof cfg.mascot_size === 'number' && Number.isFinite(cfg.mascot_size) ? clampMascotSize(cfg.mascot_size) : null
    const remoteMobileSize =
      typeof cfg.mascot_mobile_size === 'number' && Number.isFinite(cfg.mascot_mobile_size)
        ? clampMascotMobileSize(cfg.mascot_mobile_size)
        : null

    let shouldSeedServer = false
    applyingRemote = true
    try {
      if (hasValidRemoteSkin) {
        if (activeSkinId.value !== remoteSkin) {
          activeSkinId.value = remoteSkin
          try {
            window.localStorage.setItem(MASCOT_SKIN_STORAGE_KEY, remoteSkin)
          } catch {
            // ignore
          }
        }
      } else if (activeSkinId.value !== DEFAULT_MASCOT_SKIN_ID) {
        shouldSeedServer = true
      }

      if (remoteDesktopSize !== null) {
        if (mascotSize.value !== remoteDesktopSize) {
          mascotSize.value = remoteDesktopSize
          try {
            window.localStorage.setItem(MASCOT_SIZE_STORAGE_KEY, String(remoteDesktopSize))
          } catch {
            // ignore
          }
        }
      } else if (mascotSize.value !== DEFAULT_MASCOT_SIZE) {
        shouldSeedServer = true
      }

      if (remoteMobileSize !== null) {
        if (mascotMobileSize.value !== remoteMobileSize) {
          mascotMobileSize.value = remoteMobileSize
          try {
            window.localStorage.setItem(MASCOT_MOBILE_SIZE_STORAGE_KEY, String(remoteMobileSize))
          } catch {
            // ignore
          }
        }
      } else if (mascotMobileSize.value !== DEFAULT_MASCOT_MOBILE_SIZE) {
        shouldSeedServer = true
      }
      handleResize()
    } finally {
      applyingRemote = false
    }

    if (shouldSeedServer) {
      scheduleServerAppearanceSync()
    }
  } catch {
    // 静默忽略网络探测异常，避免全局悬浮控件产生干扰弹窗
  } finally {
    aiStatusFetching = false
  }
}

const mascotAriaLabel = computed(() => {
  const skinTip = `${activeSkin.value.name} · ${activeSkin.value.styleLabel}`
  if (aiAvailability.value === 'ready') {
    const modelTip = aiModelName.value ? `（${aiModelName.value}）` : ''
    return `AI 智能体已就绪${modelTip} · 当前形象：${skinTip} · 左键打开对话，拖拽换位，右键换肤调大小`
  }
  if (aiAvailability.value === 'unconfigured') {
    return `AI 智能体未配置或已停用 · 当前形象：${skinTip} · 左键查看配置，右键换肤调大小`
  }
  return `AI 智能体助手 · 当前形象：${skinTip}（左键打开，拖拽换位，右键换肤）`
})

const aiStatusSummary = computed(() => {
  if (aiAvailability.value === 'ready') {
    return {
      text: aiModelName.value ? `已就绪 · ${aiModelName.value}` : 'AI 智能体已就绪',
      dotClass: 'bg-emerald-500 shadow-[0_0_6px_rgba(16,185,129,0.6)]',
    }
  }
  if (aiAvailability.value === 'unconfigured') {
    return {
      text: 'AI 未配置或未开启',
      dotClass: 'bg-amber-400 shadow-[0_0_6px_rgba(251,191,36,0.5)]',
    }
  }
  return {
    text: 'AI 状态探测中',
    dotClass: 'bg-zinc-400',
  }
})

watch(
  canShowMascotControl,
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

watch(activeSkinId, (id) => {
  try {
    window.localStorage.setItem(MASCOT_SKIN_STORAGE_KEY, id)
  } catch {
    // ignore storage write error
  }
  handleResize()
  scheduleServerAppearanceSync()
})

watch(mascotSize, (val) => {
  const clamped = clampMascotSize(val)
  if (clamped !== val) {
    mascotSize.value = clamped
    return
  }
  try {
    window.localStorage.setItem(MASCOT_SIZE_STORAGE_KEY, String(clamped))
  } catch {
    // ignore storage write error
  }
  handleResize()
  scheduleServerAppearanceSync()
})

watch(mascotMobileSize, (val) => {
  const clamped = clampMascotMobileSize(val)
  if (clamped !== val) {
    mascotMobileSize.value = clamped
    return
  }
  try {
    window.localStorage.setItem(MASCOT_MOBILE_SIZE_STORAGE_KEY, String(clamped))
  } catch {
    // ignore storage write error
  }
  handleResize()
  scheduleServerAppearanceSync()
})

watch(mascotCustomizerOpen, (isOpen) => {
  if (isOpen) {
    void refreshAiAvailability()
  }
})

let pointerId: number | null = null
let startClientX = 0
let startClientY = 0
let startX = 0
let startY = 0
let movedEnough = false
let longPressTimer: number | null = null
let longPressTriggered = false

function clearLongPressTimer() {
  if (longPressTimer !== null) {
    window.clearTimeout(longPressTimer)
    longPressTimer = null
  }
}

function clampPos(x: number, y: number): { x: number; y: number } {
  const bottomGuard = isMobileViewport.value ? 86 : EDGE_PADDING
  const maxX = Math.max(EDGE_PADDING, window.innerWidth - mascotWidth.value - EDGE_PADDING)
  const maxY = Math.max(EDGE_PADDING + 56, window.innerHeight - mascotHeight.value - bottomGuard)
  return {
    x: Math.min(maxX, Math.max(EDGE_PADDING, Math.round(x))),
    y: Math.min(maxY, Math.max(EDGE_PADDING + 56, Math.round(y))),
  }
}

function defaultPos(): { x: number; y: number } {
  // 默认位于右侧中下方，巧妙避开首页右下角「自定义首页」按钮
  const isMobile = window.innerWidth < 768
  const bottomOffset = isMobile ? 148 : 96
  return clampPos(window.innerWidth - mascotWidth.value - 20, window.innerHeight - mascotHeight.value - bottomOffset)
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

function selectSkin(id: string) {
  activeSkinId.value = id
}

function resetAppearance() {
  activeSkinId.value = DEFAULT_MASCOT_SKIN_ID
  mascotSize.value = DEFAULT_MASCOT_SIZE
  mascotMobileSize.value = DEFAULT_MASCOT_MOBILE_SIZE
  const def = defaultPos()
  pos.x = def.x
  pos.y = def.y
  savePos()
  scheduleServerAppearanceSync()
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
  longPressTriggered = false
  dragging.value = true
  clearLongPressTimer()
  // 手机/触屏端支持长按看板娘直接打开「形象与大小」弹窗（零遮挡按键，移动即自动取消）
  if (e.pointerType === 'touch') {
    longPressTimer = window.setTimeout(() => {
      longPressTimer = null
      if (!movedEnough && dragging.value) {
        longPressTriggered = true
        dragging.value = false
        pointerId = null
        openMascotCustomizer()
      }
    }, 550)
  }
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
    clearLongPressTimer()
  }
  if (movedEnough) {
    const clamped = clampPos(startX + dx, startY + dy)
    pos.x = clamped.x
    pos.y = clamped.y
  }
}

function onPointerUp(e: PointerEvent) {
  clearLongPressTimer()
  if (longPressTriggered) {
    longPressTriggered = false
    return
  }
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
  isMobileViewport.value = window.innerWidth < 768
  if (!initialized.value) return
  const clamped = clampPos(pos.x, pos.y)
  pos.x = clamped.x
  pos.y = clamped.y
}

function onWindowKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape' && mascotCustomizerOpen.value) {
    closeMascotCustomizer()
  }
}

function onVisibilityChange() {
  if (document.visibilityState === 'visible' && canShowMascotControl.value) {
    void refreshAiAvailability()
  }
}

onMounted(() => {
  loadSavedPos()
  window.addEventListener('resize', handleResize)
  window.addEventListener('keydown', onWindowKeydown)
  document.addEventListener('visibilitychange', onVisibilityChange)
})

onBeforeUnmount(() => {
  clearLongPressTimer()
  if (syncTimer !== null) {
    window.clearTimeout(syncTimer)
    syncTimer = null
  }
  window.removeEventListener('resize', handleResize)
  window.removeEventListener('keydown', onWindowKeydown)
  document.removeEventListener('visibilitychange', onVisibilityChange)
})
</script>

<template>
  <Teleport to="body">
    <!-- 无底座纯享立绘桌宠：点击打开 AI，拖动换位，右键/角落图标换肤调大小 -->
    <div
      v-if="visible && initialized"
      data-agent-overlay="mascot"
      class="agent-mascot-wrap group fixed z-[45] select-none touch-none"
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
      @contextmenu.prevent="openMascotCustomizer"
      @keydown.enter.prevent="toggleDrawer"
      @keydown.space.prevent="toggleDrawer"
    >
      <div
        class="agent-mascot-figure relative inline-flex items-center justify-center transition-transform duration-200"
        :class="[
          drawerOpen ? 'is-open scale-105' : 'group-hover:scale-[1.04]',
          dragging ? 'scale-105 !animate-none' : 'mascot-float',
        ]"
      >
        <img
          :src="activeSkin.src"
          :alt="`${activeSkin.name}（${activeSkin.styleLabel}）`"
          draggable="false"
          class="mascot-sticker pointer-events-none block w-auto max-w-none select-none object-contain"
          :style="{ height: `${mascotHeight}px` }"
        />
      </div>

      <!-- 桌面端悬停浮现迷你换肤/大小按钮（手机端隐藏避免遮挡小立绘；手机端可长按看板娘或在 AI 悬浮窗顶栏点「形象」调节） -->
      <button
        type="button"
        class="mascot-tune-btn hidden sm:flex absolute -top-2 -right-3 z-20 h-6 w-6 items-center justify-center rounded-full border opacity-0 shadow-sm backdrop-blur-md transition-all duration-150 group-hover:opacity-100 focus:opacity-100"
        title="更换看板娘形象与调节大小（也可右键小人）"
        aria-label="更换看板娘形象与调节大小"
        @pointerdown.stop
        @pointerup.stop
        @click.stop="openMascotCustomizer"
      >
        <Palette :size="12" />
      </button>
    </div>

    <!-- 居中毛玻璃形象与大小设置弹窗 -->
    <Transition name="mascot-modal-fade">
      <div
        v-if="customizerVisible"
        data-agent-overlay="mascot-customizer"
        class="fixed inset-0 z-[70] flex items-center justify-center bg-black/45 p-3 backdrop-blur-sm"
        @click.self="closeMascotCustomizer"
      >
        <div
          class="modal-surface mascot-customizer-dialog relative flex max-h-[88dvh] w-full max-w-[780px] flex-col overflow-hidden rounded-[24px] sm:rounded-[28px]"
          role="dialog"
          aria-modal="true"
          aria-label="AI 看板娘形象与大小设置"
        >
          <!-- 头部 -->
          <div class="flex items-start justify-between gap-3 border-b border-[hsl(var(--border)/0.7)] px-5 py-4">
            <div class="min-w-0">
              <div class="flex flex-wrap items-center gap-2">
                <span class="flex h-7 w-7 items-center justify-center rounded-xl bg-[hsl(var(--primary)/0.14)] text-[hsl(var(--primary))]">
                  <Sparkles :size="15" />
                </span>
                <h3 class="text-base font-semibold tracking-tight text-[hsl(var(--foreground))]">
                  桌面 AI 看板娘形象与大小
                </h3>
                <span class="inline-flex items-center gap-1.5 rounded-full border border-[hsl(var(--border)/0.75)] px-2.5 py-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                  <span class="h-1.5 w-1.5 rounded-full" :class="aiStatusSummary.dotClass" />
                  {{ aiStatusSummary.text }}
                </span>
              </div>
              <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">
                无底座纯立绘悬浮展示 · 14 套本地素材，形象自动云端跨端同步（电脑/手机显示尺寸独立调节与记忆）
              </p>
            </div>

            <button
              type="button"
              class="flex h-8 w-8 shrink-0 items-center justify-center rounded-full border border-[hsl(var(--border)/0.75)] text-[hsl(var(--muted-foreground))] transition hover:bg-[hsl(var(--muted)/0.6)] hover:text-[hsl(var(--foreground))]"
              aria-label="关闭看板娘设置"
              @click="closeMascotCustomizer"
            >
              <X :size="15" />
            </button>
          </div>

          <!-- 大小控制区 + 分类切换 -->
          <div class="space-y-3 border-b border-[hsl(var(--border)/0.55)] px-5 py-3.5">
            <div class="flex flex-wrap items-center justify-between gap-3">
              <div class="flex flex-wrap items-center gap-2">
                <span class="text-xs font-medium text-[hsl(var(--foreground))]">
                  {{ isMobileViewport ? '手机端显示尺寸' : '桌面端显示尺寸' }}
                </span>
                <div class="flex items-center gap-1">
                  <button
                    v-for="preset in activeSizePresets"
                    :key="preset.value"
                    type="button"
                    class="rounded-full border px-2.5 py-0.5 text-[11px] font-medium transition"
                    :class="
                      activeSize === preset.value
                        ? 'border-[hsl(var(--primary)/0.55)] bg-[hsl(var(--primary)/0.14)] text-[hsl(var(--primary))]'
                        : 'border-[hsl(var(--border)/0.7)] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
                    "
                    @click="activeSize = preset.value"
                  >
                    {{ preset.label }}
                  </button>
                </div>
              </div>

              <div class="flex flex-1 items-center justify-end gap-2.5 sm:max-w-[280px]">
                <input
                  v-model.number="activeSize"
                  type="range"
                  :min="activeSizeMin"
                  :max="activeSizeMax"
                  :step="MASCOT_SIZE_STEP"
                  aria-label="看板娘尺寸滑块"
                  class="h-1.5 flex-1 cursor-pointer accent-[hsl(var(--primary))]"
                />
                <span class="w-12 text-right font-mono text-xs font-semibold tabular-nums text-[hsl(var(--primary))]">
                  {{ activeSize }}px
                </span>
              </div>
            </div>

            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="flex flex-wrap items-center gap-1.5">
                <button
                  v-for="cat in MASCOT_CATEGORIES"
                  :key="cat.key"
                  type="button"
                  class="rounded-full border px-3 py-1 text-xs font-medium transition"
                  :class="
                    selectedCategory === cat.key
                      ? 'border-[hsl(var(--primary)/0.6)] bg-[hsl(var(--primary)/0.14)] text-[hsl(var(--primary))]'
                      : 'border-[hsl(var(--border)/0.65)] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
                  "
                  @click="selectedCategory = cat.key"
                >
                  {{ cat.label }}（{{ categoryCounts[cat.key] }}）
                </button>
              </div>

              <button
                type="button"
                class="inline-flex items-center gap-1 rounded-full border border-[hsl(var(--border)/0.75)] px-2.5 py-1 text-[11px] text-[hsl(var(--muted-foreground))] transition hover:text-[hsl(var(--foreground))]"
                title="恢复默认白金奇幻法师（芙莉莲 · 112px）与默认位置"
                @click="resetAppearance"
              >
                <RotateCcw :size="11" />
                恢复默认
              </button>
            </div>
          </div>

          <!-- 皮肤卡片列表 -->
          <div class="flex-1 overflow-y-auto px-5 py-4">
            <div class="grid grid-cols-2 gap-2.5 sm:grid-cols-4 md:grid-cols-5">
              <button
                v-for="skin in filteredSkins"
                :key="skin.id"
                type="button"
                class="mascot-skin-card relative flex flex-col items-center justify-between rounded-2xl border p-2.5 text-center transition-all duration-150"
                :class="
                  activeSkinId === skin.id
                    ? 'is-selected border-[hsl(var(--primary)/0.75)] bg-[hsl(var(--primary)/0.1)] shadow-[0_6px_20px_-8px_hsl(var(--primary)/0.45)]'
                    : 'border-[hsl(var(--border)/0.65)] bg-[hsl(var(--card)/0.55)] hover:border-[hsl(var(--primary)/0.45)] hover:-translate-y-0.5'
                "
                @click="selectSkin(skin.id)"
              >
                <span
                  v-if="skin.id === DEFAULT_MASCOT_SKIN_ID"
                  class="absolute top-2 left-2 rounded-full bg-[hsl(var(--primary)/0.15)] px-1.5 py-0.5 text-[9px] font-medium text-[hsl(var(--primary))]"
                >
                  默认
                </span>
                <span
                  v-if="activeSkinId === skin.id"
                  class="absolute top-2 right-2 flex h-4 w-4 items-center justify-center rounded-full bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]"
                >
                  <Check :size="10" :stroke-width="3" />
                </span>

                <div class="my-1.5 flex h-[92px] w-full items-end justify-center">
                  <img
                    :src="skin.src"
                    :alt="skin.name"
                    draggable="false"
                    class="mascot-thumb h-[86px] w-auto max-w-full select-none object-contain"
                  />
                </div>

                <div class="w-full min-w-0 pt-1">
                  <div class="truncate text-xs font-semibold text-[hsl(var(--foreground))]">
                    {{ skin.name }}
                  </div>
                  <div class="mt-0.5 truncate text-[10.5px] text-[hsl(var(--muted-foreground))]">
                    {{ skin.styleLabel }}
                  </div>
                </div>
              </button>
            </div>
          </div>

          <!-- 底部提示 -->
          <div class="flex flex-wrap items-center justify-between gap-2 border-t border-[hsl(var(--border)/0.6)] px-5 py-3 text-xs text-[hsl(var(--muted-foreground))]">
            <span>
              当前：<strong class="font-semibold text-[hsl(var(--foreground))]">{{ activeSkin.name }}</strong>（{{ activeSkin.styleLabel }} · {{ isMobileViewport ? '手机' : '桌面' }} {{ activeSize }}px）
            </span>
            <button
              type="button"
              class="rounded-full bg-[hsl(var(--primary))] px-4 py-1.5 text-xs font-medium text-[hsl(var(--primary-foreground))] shadow-sm transition hover:opacity-90"
              @click="closeMascotCustomizer"
            >
              完成
            </button>
          </div>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
@keyframes mascotFloat {
  0%, 100% {
    transform: translateY(0px);
  }
  50% {
    transform: translateY(-3px);
  }
}

.mascot-float {
  animation: mascotFloat 4.2s ease-in-out infinite;
}

.mascot-sticker {
  -webkit-user-drag: none;
}

.mascot-modal-fade-enter-active,
.mascot-modal-fade-leave-active {
  transition: opacity 0.18s ease;
}

.mascot-modal-fade-enter-from,
.mascot-modal-fade-leave-to {
  opacity: 0;
}
</style>

<style>
.agent-mascot-figure {
  --mascot-drop-shadow: drop-shadow(0 8px 16px rgba(24, 24, 27, 0.22));
}

html.dark .agent-mascot-figure {
  --mascot-drop-shadow: drop-shadow(0 10px 22px rgba(0, 0, 0, 0.72));
}

.agent-mascot-figure .mascot-sticker,
.mascot-customizer-dialog .mascot-thumb {
  filter: var(--mascot-drop-shadow);
}

.mascot-customizer-dialog {
  --mascot-drop-shadow: drop-shadow(0 6px 12px rgba(24, 24, 27, 0.16));
}

html.dark .mascot-customizer-dialog {
  --mascot-drop-shadow: drop-shadow(0 8px 16px rgba(0, 0, 0, 0.65));
}

.agent-mascot-wrap .mascot-tune-btn {
  border-color: rgba(35, 34, 38, 0.14);
  background: rgba(255, 255, 255, 0.92);
  color: #232226;
}

.agent-mascot-wrap .mascot-tune-btn:hover {
  border-color: rgba(185, 131, 47, 0.55);
  color: #b9832f;
}

html.dark .agent-mascot-wrap .mascot-tune-btn {
  border-color: rgba(229, 184, 105, 0.34);
  background: rgba(25, 24, 28, 0.92);
  color: #f4f1ea;
}

html.dark .agent-mascot-wrap .mascot-tune-btn:hover {
  border-color: rgba(229, 184, 105, 0.7);
  color: #e5b869;
}
</style>
