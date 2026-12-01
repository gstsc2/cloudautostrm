<script setup lang="ts">
import { ref, onMounted, onBeforeUnmount } from 'vue'

const chapters = [
  { id: 'top', num: '01', label: '首屏' },
  { id: 'showcase', num: '02', label: '界面' },
  { id: 'deck', num: '03', label: '堆叠' },
  { id: 'pipeline', num: '04', label: '流程' },
  { id: 'drives', num: '05', label: '网盘' },
  { id: 'ai-agent', num: '06', label: 'Vibe' },
  { id: 'deploy', num: '07', label: '部署' },
  { id: 'tutorials', num: '08', label: '教程' },
  { id: 'wiki', num: '09', label: 'Wiki' },
  { id: 'changelog', num: '10', label: '记录' },
]

const activeId = ref('top')
const visible = ref(false)

function updateActive() {
  const y = window.scrollY || 0
  visible.value = y > window.innerHeight * 0.55
  const threshold = window.innerHeight * 0.42
  let current = 'top'
  for (const ch of chapters) {
    const el = document.getElementById(ch.id)
    if (el && el.getBoundingClientRect().top <= threshold) {
      current = ch.id
    }
  }
  activeId.value = current
}

onMounted(() => {
  updateActive()
  window.addEventListener('scroll', updateActive, { passive: true })
})

onBeforeUnmount(() => {
  window.removeEventListener('scroll', updateActive)
})
</script>

<template>
  <aside
    aria-label="页面进度导航"
    class="fixed right-4 top-1/2 z-40 hidden -translate-y-1/2 flex-col items-end gap-1.5 transition-opacity duration-500 xl:flex"
    :class="visible ? 'opacity-100' : 'pointer-events-none opacity-0'"
  >
    <a
      v-for="ch in chapters"
      :key="ch.id"
      :href="`#${ch.id}`"
      class="t-subbox-alt group flex items-center gap-2 rounded-full border px-2.5 py-1 text-[11px] font-mono transition-all duration-300 backdrop-blur-md"
      :class="
        activeId === ch.id
          ? 't-ink shadow-md ring-1 ring-emerald-600/35'
          : 't-muted opacity-85 hover:opacity-100 hover:t-ink'
      "
    >
      <span
        class="transition-opacity duration-200"
        :class="activeId === ch.id ? 'opacity-100 font-semibold t-accent-text' : 'opacity-0 group-hover:opacity-100'"
      >
        {{ ch.label }}
      </span>
      <span class="font-semibold">{{ ch.num }}</span>
      <span
        class="h-1.5 rounded-full transition-all duration-300"
        :class="activeId === ch.id ? 'w-4 bg-gradient-to-r from-[#e6bf73] to-emerald-500' : 'w-1.5 bg-current opacity-30 group-hover:opacity-75'"
      />
    </a>
  </aside>
</template>
