<script setup lang="ts">
import { onMounted, onBeforeUnmount, ref } from 'vue'
import { Check } from 'lucide-vue-next'

const containerRef = ref<HTMLElement | null>(null)
const progress = ref(0.25)

const milestones = [
  { id: '01', label: '抓链入库', x: 100, y: 86, threshold: 0.1 },
  { id: '02', label: 'TMDB 改名', x: 300, y: 42, threshold: 0.3 },
  { id: '03', label: '网盘归档', x: 500, y: 26, threshold: 0.5 },
  { id: '04', label: '.strm 映射', x: 700, y: 42, threshold: 0.72 },
  { id: '05', label: '302 直链', x: 900, y: 86, threshold: 0.9 },
]

function updateProgress() {
  const el = containerRef.value
  if (!el) return
  const rect = el.getBoundingClientRect()
  const vh = window.innerHeight || 800
  const raw = (vh * 0.85 - rect.top) / (vh * 0.65)
  progress.value = Math.min(1, Math.max(0.15, raw))
}

onMounted(() => {
  updateProgress()
  window.addEventListener('scroll', updateProgress, { passive: true })
  window.addEventListener('resize', updateProgress)
})

onBeforeUnmount(() => {
  window.removeEventListener('scroll', updateProgress)
  window.removeEventListener('resize', updateProgress)
})
</script>

<template>
  <div ref="containerRef" class="relative mx-auto mt-10 hidden max-w-5xl lg:block" aria-hidden="true">
    <div class="relative h-28 w-full overflow-visible">
      <svg viewBox="0 0 1000 110" class="h-full w-full overflow-visible" fill="none">
        <defs>
          <linearGradient id="mossArcGrad" x1="0%" y1="0%" x2="100%" y2="0%">
            <stop offset="0%" stop-color="#e6bf73" stop-opacity="0.65" />
            <stop offset="50%" stop-color="#15803d" stop-opacity="0.95" />
            <stop offset="100%" stop-color="#10b981" stop-opacity="0.95" />
          </linearGradient>
        </defs>

        <path
          d="M 100 86 Q 500 -34 900 86"
          stroke="rgba(148, 163, 184, 0.3)"
          stroke-width="2"
          stroke-dasharray="4 6"
        />

        <path
          d="M 100 86 Q 500 -34 900 86"
          stroke="url(#mossArcGrad)"
          stroke-width="2.8"
          stroke-linecap="round"
          pathLength="1"
          stroke-dasharray="1"
          :stroke-dashoffset="1 - progress"
          class="transition-[stroke-dashoffset] duration-150 ease-out"
        />
      </svg>

      <div
        v-for="m in milestones"
        :key="m.id"
        class="absolute -translate-x-1/2 -translate-y-1/2 transition-all duration-300"
        :style="{
          left: `${(m.x / 1000) * 100}%`,
          top: `${(m.y / 110) * 100}%`,
        }"
      >
        <div
          class="flex h-8 w-8 items-center justify-center rounded-full border text-xs font-semibold transition-all duration-300"
          :class="
            progress >= m.threshold
              ? 'cinema-gold-btn scale-105 border-emerald-500/40 shadow-lg'
              : 't-subbox-alt t-muted t-border'
          "
        >
          <Check v-if="progress >= m.threshold" class="h-4 w-4 stroke-[2.5]" />
          <span v-else class="font-mono text-[10px]">{{ m.id }}</span>
        </div>
        <div
          class="mt-1.5 whitespace-nowrap text-center font-mono text-[11px] font-semibold tracking-wide transition-colors"
          :class="progress >= m.threshold ? 't-ink' : 't-muted'"
        >
          {{ m.label }}
        </div>
      </div>
    </div>
  </div>
</template>
