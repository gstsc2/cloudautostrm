<script setup lang="ts">
import { onMounted, onBeforeUnmount, ref } from 'vue'
import { useSiteExperience } from '../composables/useSiteExperience'

const props = withDefaults(
  defineProps<{
    enabled?: boolean
  }>(),
  {
    enabled: true,
  },
)

const { theme } = useSiteExperience()

const isFinePointer = ref(false)
const visible = ref(false)
const cursorLabel = ref('')
const isInteractive = ref(false)
const isClicking = ref(false)

const dotPos = ref({ x: -100, y: -100 })
const ringPos = ref({ x: -100, y: -100 })

let targetX = -100
let targetY = -100
let currentX = -100
let currentY = -100
let rafId = 0

function onMouseMove(e: MouseEvent) {
  if (!props.enabled || !isFinePointer.value) return
  visible.value = true
  targetX = e.clientX
  targetY = e.clientY
  dotPos.value = { x: e.clientX, y: e.clientY }

  const el = e.target as HTMLElement | null
  if (!el) return

  const cursorTarget = el.closest('[data-cursor]') as HTMLElement | null
  if (cursorTarget) {
    isInteractive.value = true
    cursorLabel.value = cursorTarget.getAttribute('data-cursor') || ''
    return
  }

  const actionable = el.closest('a, button, [role="button"], summary')
  if (actionable) {
    isInteractive.value = true
    cursorLabel.value = ''
  } else {
    isInteractive.value = false
    cursorLabel.value = ''
  }
}

function onMouseDown() {
  isClicking.value = true
}

function onMouseUp() {
  isClicking.value = false
}

function onMouseLeave() {
  visible.value = false
}

function tick() {
  currentX += (targetX - currentX) * 0.18
  currentY += (targetY - currentY) * 0.18
  ringPos.value = { x: currentX, y: currentY }
  rafId = window.requestAnimationFrame(tick)
}

onMounted(() => {
  const mq = window.matchMedia('(hover: hover) and (pointer: fine)')
  isFinePointer.value = mq.matches
  if (!isFinePointer.value) return

  window.addEventListener('mousemove', onMouseMove, { passive: true })
  window.addEventListener('mousedown', onMouseDown, { passive: true })
  window.addEventListener('mouseup', onMouseUp, { passive: true })
  document.addEventListener('mouseleave', onMouseLeave)
  rafId = window.requestAnimationFrame(tick)
})

onBeforeUnmount(() => {
  window.cancelAnimationFrame(rafId)
  window.removeEventListener('mousemove', onMouseMove)
  window.removeEventListener('mousedown', onMouseDown)
  window.removeEventListener('mouseup', onMouseUp)
  document.removeEventListener('mouseleave', onMouseLeave)
})
</script>

<template>
  <div
    v-if="enabled && isFinePointer && visible"
    class="pointer-events-none fixed inset-0 z-[70] overflow-hidden"
    aria-hidden="true"
  >
    <div
      class="absolute -translate-x-1/2 -translate-y-1/2 rounded-full border transition-[width,height,border-color] duration-200 ease-out"
      :class="[
        isClicking
          ? theme === 'cinema'
            ? 'h-7 w-7 border-[#f3d999] bg-[#e6bf73]/20'
            : 'h-7 w-7 border-emerald-700 bg-emerald-500/15'
          : isInteractive
            ? theme === 'cinema'
              ? 'h-11 w-11 border-[#f3d999]/80 bg-transparent'
              : 'h-11 w-11 border-emerald-700/80 bg-transparent'
            : theme === 'cinema'
              ? 'h-8 w-8 border-[#e6bf73]/45 bg-transparent'
              : 'h-8 w-8 border-slate-900/35 bg-transparent',
      ]"
      :style="{
        left: `${ringPos.x}px`,
        top: `${ringPos.y}px`,
      }"
    >
      <span
        class="absolute top-1/2 -left-1.5 h-[1px] w-1.5 -translate-y-1/2"
        :class="theme === 'cinema' ? 'bg-[#e6bf73]/70' : 'bg-slate-900/45'"
      />
      <span
        class="absolute top-1/2 -right-1.5 h-[1px] w-1.5 -translate-y-1/2"
        :class="theme === 'cinema' ? 'bg-[#e6bf73]/70' : 'bg-slate-900/45'"
      />
    </div>

    <div
      v-if="cursorLabel"
      class="absolute -translate-x-1/2 rounded-full border px-2 py-0.5 font-mono text-[9px] font-semibold tracking-wider shadow-md"
      :class="theme === 'cinema' ? 'border-[#e6bf73]/40 bg-[#141210] text-[#f3d999]' : 'border-slate-900/15 bg-[#111315] text-white'"
      :style="{
        left: `${ringPos.x}px`,
        top: `${ringPos.y - 40}px`,
      }"
    >
      {{ cursorLabel }}
    </div>

    <div
      class="absolute h-1.5 w-1.5 -translate-x-1/2 -translate-y-1/2 rounded-full"
      :class="theme === 'cinema' ? 'bg-[#f3d999]' : 'bg-emerald-700'"
      :style="{
        left: `${dotPos.x}px`,
        top: `${dotPos.y}px`,
      }"
    />
  </div>
</template>
