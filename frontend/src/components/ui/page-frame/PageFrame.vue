<script setup lang="ts">
import { ref } from 'vue'

withDefaults(
  defineProps<{
    /** 内容区额外内边距预设：normal（默认 p-4 sm:p-6）、compact（p-3.5 sm:p-5）、none（由内部自行控制） */
    padding?: 'normal' | 'compact' | 'none'
    /** 是否启用指针漫游边框柔光特效（默认开启） */
    ambientGlow?: boolean
  }>(),
  {
    padding: 'normal',
    ambientGlow: true,
  },
)

const frameRef = ref<HTMLElement | null>(null)
const pointerActive = ref(false)
let rafId = 0
let lastX = 0
let lastY = 0

function handlePointerMove(ev: PointerEvent) {
  const el = frameRef.value
  if (!el) return
  const rect = el.getBoundingClientRect()
  lastX = ev.clientX - rect.left
  lastY = ev.clientY - rect.top
  pointerActive.value = true
  if (rafId) return
  rafId = window.requestAnimationFrame(() => {
    rafId = 0
    if (frameRef.value) {
      frameRef.value.style.setProperty('--pf-mx', `${Math.round(lastX)}px`)
      frameRef.value.style.setProperty('--pf-my', `${Math.round(lastY)}px`)
    }
  })
}

function handlePointerLeave() {
  pointerActive.value = false
  if (rafId) {
    window.cancelAnimationFrame(rafId)
    rafId = 0
  }
}
</script>

<template>
  <section
    ref="frameRef"
    class="page-workspace-frame"
    :class="[
      padding === 'normal' ? 'p-4 sm:p-6' : padding === 'compact' ? 'p-3.5 sm:p-5' : '',
      ambientGlow && pointerActive ? 'page-workspace-frame--glowing' : '',
    ]"
    @pointermove="ambientGlow ? handlePointerMove($event) : undefined"
    @pointerleave="ambientGlow ? handlePointerLeave() : undefined"
  >
    <!-- 顶部 1px 细腻镜面高光线 -->
    <span class="page-workspace-frame__specular" aria-hidden="true" />
    <!-- 指针漫游外框柔光描边层（仅作用于 1.5px 边沿，纯 GPU 合成零重排） -->
    <span v-if="ambientGlow" class="page-workspace-frame__sheen" aria-hidden="true" />
    <div class="relative z-[1] min-w-0">
      <slot />
    </div>
  </section>
</template>
