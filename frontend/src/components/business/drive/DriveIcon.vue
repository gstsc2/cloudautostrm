<script setup lang="ts">
import { computed } from 'vue'

type DriveVisual = { glyph: string; bg: string }

const DRIVE_VISUALS: Record<string, DriveVisual> = {
  quark: { glyph: '夸', bg: 'linear-gradient(135deg,#5a86ff,#2f5cf0)' },
  '115': { glyph: '115', bg: 'linear-gradient(135deg,#ff9f45,#f5720c)' },
  baidu: { glyph: '百', bg: 'linear-gradient(135deg,#5478ff,#2148d8)' },
  xunlei: { glyph: '迅', bg: 'linear-gradient(135deg,#54b8ff,#1f7fd8)' },
  aliyun: { glyph: '阿', bg: 'linear-gradient(135deg,#ff8a3d,#f25d0a)' },
  uc: { glyph: 'U', bg: 'linear-gradient(135deg,#9b7bff,#6a4af0)' },
  '123pan': { glyph: '123', bg: 'linear-gradient(135deg,#5b9bff,#2f6ef0)' },
  cloud189: { glyph: '天', bg: 'linear-gradient(135deg,#5cb3ff,#1878e0)' },
  cloud139: { glyph: '移', bg: 'linear-gradient(135deg,#63c8ff,#159be8)' },
  guangya: { glyph: '光', bg: 'linear-gradient(135deg,#4fd8a4,#0fa96e)' },
  magnet: { glyph: '磁', bg: 'linear-gradient(135deg,#f472b6,#db2777)' },
}

const FALLBACK_BG = 'linear-gradient(135deg,#9ca3af,#6b7280)'

const props = withDefaults(
  defineProps<{
    code?: string | null
    name?: string
    size?: 'xs' | 'sm' | 'md' | 'lg'
  }>(),
  {
    code: '',
    name: '',
    size: 'md',
  },
)

const visual = computed<DriveVisual>(() => {
  const key = String(props.code || '').trim().toLowerCase()
  const hit = DRIVE_VISUALS[key]
  if (hit) return hit
  const glyph = (props.name || key || '?').replace(/\s*(网盘|云盘)$/, '').slice(0, 2) || '?'
  return { glyph, bg: FALLBACK_BG }
})

const sizeClass = computed(
  () =>
    ({
      xs: 'h-5 w-5 rounded text-[9px]',
      sm: 'h-7 w-7 rounded-md text-[10px]',
      md: 'h-9 w-9 rounded-lg text-[11px]',
      lg: 'h-10 w-10 rounded-xl text-xs',
    })[props.size],
)
</script>

<template>
  <span
    :class="[
      'inline-flex shrink-0 items-center justify-center font-bold tracking-tight text-white shadow-sm ring-1 ring-black/10 select-none',
      sizeClass,
    ]"
    :style="{ backgroundImage: visual.bg }"
    :title="name || code || ''"
    aria-hidden="true"
  >
    {{ visual.glyph }}
  </span>
</template>
