<script setup lang="ts">
import { computed, defineAsyncComponent, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { Columns2, Minimize2, Move, Palette, RotateCcw, Sparkles } from 'lucide-vue-next'
import { useAgentDrawer } from '@/composables/useAgentDrawer'

const AgentWorkspace = defineAsyncComponent(() => import('./AgentWorkspace.vue'))

const POS_STORAGE_KEY = 'cloudautostrm_agent_bubble_pos_v1'
const SIZE_STORAGE_KEY = 'cloudautostrm_agent_bubble_wide_v1'

const route = useRoute()
const {
  drawerOpen,
  closeDrawer,
  openMascotCustomizer,
  retainOverlayObserver,
  releaseOverlayObserver,
} = useAgentDrawer()

// 懒挂载 + v-show：打开后跨页切换、临时收起均保留当前对话与输入草稿
const hasEverOpened = ref(false)
const isVisible = computed(() => drawerOpen.value && route.path !== '/agent')

function loadStoredWide(): boolean {
  try {
    return localStorage.getItem(SIZE_STORAGE_KEY) === '1'
  } catch {
    return false
  }
}

function loadStoredOffset(): { x: number; y: number } {
  try {
    const raw = localStorage.getItem(POS_STORAGE_KEY)
    if (!raw) return { x: 0, y: 0 }
    const parsed = JSON.parse(raw)
    const x = Number(parsed?.x)
    const y = Number(parsed?.y)
    if (Number.isFinite(x) && Number.isFinite(y)) {
      return { x, y }
    }
  } catch {
    // 忽略异常存储
  }
  return { x: 0, y: 0 }
}

const isWide = ref<boolean>(loadStoredWide())
const offset = ref<{ x: number; y: number }>(loadStoredOffset())
const isDragging = ref(false)
const shellRef = ref<HTMLElement | null>(null)

let dragStartX = 0
let dragStartY = 0
let originX = 0
let originY = 0

const hasCustomOffset = computed(() => Math.abs(offset.value.x) > 4 || Math.abs(offset.value.y) > 4)

function persistOffset() {
  try {
    localStorage.setItem(POS_STORAGE_KEY, JSON.stringify(offset.value))
  } catch {
    // 忽略隐私模式
  }
}

function toggleWide() {
  isWide.value = !isWide.value
  try {
    localStorage.setItem(SIZE_STORAGE_KEY, isWide.value ? '1' : '0')
  } catch {
    // 忽略隐私模式
  }
  clampPositionToViewport()
}

function resetPosition() {
  offset.value = { x: 0, y: 0 }
  persistOffset()
}

function clampPositionToViewport() {
  if (typeof window === 'undefined') return
  const vw = window.innerWidth
  const vh = window.innerHeight
  if (vw < 640) {
    offset.value = { x: 0, y: 0 }
    return
  }
  const margin = 20
  const panelW = Math.min(isWide.value ? 720 : 440, vw - margin * 2)
  const panelH = Math.min(Math.round(vh * 0.76), 640)
  // 右下角为锚点：向左/向上为负偏移，保证始终在可视区内
  const minX = -Math.max(0, vw - panelW - margin * 2)
  const minY = -Math.max(0, vh - panelH - margin * 2)
  offset.value = {
    x: Math.max(minX, Math.min(8, offset.value.x)),
    y: Math.max(minY, Math.min(8, offset.value.y)),
  }
}

watch(
  drawerOpen,
  (open) => {
    if (open) {
      hasEverOpened.value = true
      clampPositionToViewport()
    }
  },
  { immediate: true },
)

function onDragPointerDown(e: PointerEvent) {
  if (typeof window !== 'undefined' && window.innerWidth < 640) return
  if ((e.target as HTMLElement | null)?.closest('button')) return
  isDragging.value = true
  dragStartX = e.clientX
  dragStartY = e.clientY
  originX = offset.value.x
  originY = offset.value.y
  window.addEventListener('pointermove', onDragPointerMove)
  window.addEventListener('pointerup', onDragPointerUp)
  window.addEventListener('pointercancel', onDragPointerUp)
}

function onDragPointerMove(e: PointerEvent) {
  if (!isDragging.value) return
  offset.value = {
    x: originX + (e.clientX - dragStartX),
    y: originY + (e.clientY - dragStartY),
  }
  clampPositionToViewport()
}

function onDragPointerUp() {
  if (!isDragging.value) return
  isDragging.value = false
  window.removeEventListener('pointermove', onDragPointerMove)
  window.removeEventListener('pointerup', onDragPointerUp)
  window.removeEventListener('pointercancel', onDragPointerUp)
  persistOffset()
}

const shellStyle = computed(() => {
  if (typeof window !== 'undefined' && window.innerWidth < 640) {
    return {}
  }
  return {
    transform: `translate3d(${offset.value.x}px, ${offset.value.y}px, 0)`,
  }
})

function onKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape' && isVisible.value) {
    closeDrawer()
  }
}

function onWindowResize() {
  clampPositionToViewport()
}

onMounted(() => {
  window.addEventListener('keydown', onKeydown)
  window.addEventListener('resize', onWindowResize)
  retainOverlayObserver()
})
onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeydown)
  window.removeEventListener('resize', onWindowResize)
  onDragPointerUp()
  releaseOverlayObserver()
})
</script>

<template>
  <Teleport to="body">
    <Transition name="agent-spotlight">
        <div
          v-if="hasEverOpened"
          v-show="isVisible"
          data-agent-overlay="drawer"
          class="pointer-events-none fixed inset-0 z-50 flex items-end justify-center p-2.5 sm:items-end sm:justify-end sm:p-5"
        >
          <div
            ref="shellRef"
            role="dialog"
            aria-modal="false"
            aria-label="AI 智能体悬浮窗"
            :style="shellStyle"
            class="agent-spotlight-shell pointer-events-auto relative flex flex-col overflow-hidden w-full h-[84dvh] rounded-[22px] sm:h-[min(76dvh,640px)] sm:rounded-[24px]"
            :class="[
              isWide ? 'sm:max-w-[720px]' : 'sm:max-w-[440px]',
              isDragging ? 'select-none transition-none' : 'agent-spotlight-smooth',
            ]"
          >
            <!-- 方案 2 · 悬浮气泡岛顶部拖拽操控条（零遮罩，切页不关闭） -->
            <div
              class="agent-spotlight-bar relative flex h-9 shrink-0 items-center justify-between gap-2 border-b px-3.5 text-[11px] select-none"
              :class="isDragging ? 'cursor-grabbing' : 'sm:cursor-grab'"
              title="按住拖动悬浮窗位置，双击一键复位右下角；背后页面可直接点击浏览"
              @pointerdown="onDragPointerDown"
              @dblclick="resetPosition"
            >
              <div class="flex min-w-0 items-center gap-1.5 text-[hsl(var(--muted-foreground))]">
                <Sparkles :size="12" class="shrink-0 text-indigo-500 dark:text-indigo-400" />
                <span class="font-medium text-[hsl(var(--foreground)/0.85)]">AI 悬浮窗</span>
                <span class="hidden truncate sm:inline opacity-75">· 可拖拽，切页不关闭</span>
              </div>

              <!-- 居中极简抓手条 -->
              <div class="pointer-events-none hidden sm:flex items-center gap-1 opacity-40">
                <Move :size="11" />
                <span class="h-1 w-8 rounded-full bg-current" />
              </div>

              <div class="flex shrink-0 items-center gap-1">
                <button
                  type="button"
                  class="agent-bar-btn inline-flex h-6 items-center gap-1 rounded-lg px-1.5 text-[11px] transition"
                  title="切换桌面看板娘皮肤与大小"
                  @click.stop="openMascotCustomizer"
                >
                  <Palette :size="11" />
                  <span>形象</span>
                </button>
                <button
                  v-if="hasCustomOffset"
                  type="button"
                  class="agent-bar-btn hidden sm:inline-flex h-6 items-center gap-1 rounded-lg px-1.5 text-[11px] transition"
                  title="复位至右下角"
                  @click.stop="resetPosition"
                >
                  <RotateCcw :size="11" />
                  <span>复位</span>
                </button>
                <button
                  type="button"
                  class="agent-bar-btn hidden sm:inline-flex h-6 items-center gap-1 rounded-lg px-1.5 text-[11px] transition"
                  :title="isWide ? '恢复标准气泡岛（440px）' : '展开宽屏视图（720px）'"
                  @click.stop="toggleWide"
                >
                  <Columns2 :size="11" />
                  <span>{{ isWide ? '标准' : '宽屏' }}</span>
                </button>
                <button
                  type="button"
                  class="agent-bar-btn inline-flex h-6 items-center gap-1 rounded-lg px-1.5 text-[11px] transition"
                  title="最小化回悬浮机器人（保留对话，Esc 也可收起）"
                  @click.stop="closeDrawer"
                >
                  <Minimize2 :size="11" />
                  <span class="hidden sm:inline">收起</span>
                </button>
              </div>
            </div>

            <div class="flex min-h-0 flex-1 flex-col overflow-hidden">
              <AgentWorkspace mode="drawer" @close-drawer="closeDrawer" />
            </div>
          </div>
        </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
/* 方案 2 · 右下角独立悬浮气泡岛（从右下角机器人位置丝滑放大展开） */
.agent-spotlight-shell {
  transform-origin: bottom right;
  background: rgba(255, 255, 255, 0.96);
  backdrop-filter: blur(18px);
  -webkit-backdrop-filter: blur(18px);
  border: 1px solid rgba(15, 23, 42, 0.11);
  box-shadow:
    inset 0 1px 0 rgba(255, 255, 255, 0.96),
    0 28px 72px -14px rgba(15, 23, 42, 0.24),
    0 8px 22px -6px rgba(15, 23, 42, 0.09);
}

.agent-spotlight-shell::before {
  content: "";
  position: absolute;
  inset: 0 0 auto 0;
  height: 1.5px;
  pointer-events: none;
  z-index: 20;
  background: linear-gradient(
    90deg,
    transparent 6%,
    rgba(59, 130, 246, 0.45) 35%,
    rgba(139, 92, 246, 0.5) 50%,
    rgba(14, 165, 233, 0.45) 65%,
    transparent 94%
  );
}

.agent-spotlight-smooth {
  transition:
    max-width 0.24s cubic-bezier(0.22, 1, 0.36, 1),
    transform 0.24s cubic-bezier(0.22, 1, 0.36, 1),
    box-shadow 0.2s ease;
}

.agent-spotlight-bar {
  background: linear-gradient(180deg, #f8faff 0%, #ffffff 100%);
  border-color: rgba(15, 23, 42, 0.08);
}

.agent-bar-btn {
  color: #475569;
  background: rgba(15, 23, 42, 0.04);
}
.agent-bar-btn:hover {
  color: #0f172a;
  background: rgba(15, 23, 42, 0.09);
}

/* 居中弹性聚光弹出/收起动效 */
.agent-spotlight-enter-active,
.agent-spotlight-leave-active {
  transition: opacity 0.22s ease;
}
.agent-spotlight-enter-active .agent-spotlight-shell {
  transition:
    transform 0.3s cubic-bezier(0.22, 1, 0.36, 1),
    opacity 0.22s ease-out;
}
.agent-spotlight-leave-active .agent-spotlight-shell {
  transition:
    transform 0.18s cubic-bezier(0.4, 0, 1, 1),
    opacity 0.16s ease-in;
}
.agent-spotlight-enter-from,
.agent-spotlight-leave-to {
  opacity: 0;
}
.agent-spotlight-enter-from .agent-spotlight-shell {
  opacity: 0;
  transform: translateY(16px) scale(0.95) !important;
}
.agent-spotlight-leave-to .agent-spotlight-shell {
  opacity: 0;
  transform: translateY(10px) scale(0.97) !important;
}
</style>

<style>
/* 非 scoped 暗色覆盖：避免 Vue scoped + Tailwind v4 将 :global(.dark) 裁成裸 .dark */
html.dark .agent-spotlight-shell {
  background: rgba(18, 21, 29, 0.96);
  border-color: rgba(255, 255, 255, 0.13);
  box-shadow:
    inset 0 1px 0 rgba(255, 255, 255, 0.14),
    0 32px 80px -12px rgba(0, 0, 0, 0.78),
    0 0 0 1px rgba(255, 255, 255, 0.05);
}

html.dark .agent-spotlight-bar {
  background: linear-gradient(180deg, rgba(30, 41, 59, 0.5) 0%, rgba(18, 21, 29, 0.96) 100%);
  border-color: rgba(255, 255, 255, 0.09);
}

html.dark .agent-bar-btn {
  color: #cbd5e1;
  background: rgba(255, 255, 255, 0.07);
}
html.dark .agent-bar-btn:hover {
  color: #ffffff;
  background: rgba(255, 255, 255, 0.15);
}
</style>
