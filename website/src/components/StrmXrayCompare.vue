<script setup lang="ts">
import { ref } from 'vue'
import { HardDrive, FileCode2, MoveHorizontal, Film } from 'lucide-vue-next'
import { useSiteExperience } from '../composables/useSiteExperience'

const { playTick } = useSiteExperience()

const splitPercent = ref(52)
const containerRef = ref<HTMLElement | null>(null)
const dragging = ref(false)
let lastBucket = 2

const files = [
  { name: '沙丘2 (2024).2160p.HDR.mkv', cloudSize: '68.4 GB', strmSize: '68 Bytes' },
  { name: '庆余年.S02E01-E36.4K.合集', cloudSize: '184.2 GB', strmSize: '2.4 KB' },
  { name: '葬送的芙莉莲.S01.BluRay', cloudSize: '44.6 GB', strmSize: '1.9 KB' },
  { name: '繁花.2023.4K.DolbyVision', cloudSize: '96.8 GB', strmSize: '2.1 KB' },
]

function setSplitFromClientX(clientX: number) {
  const el = containerRef.value
  if (!el) return
  const rect = el.getBoundingClientRect()
  const raw = ((clientX - rect.left) / rect.width) * 100
  const clamped = Math.min(94, Math.max(6, Math.round(raw)))
  splitPercent.value = clamped
  const bucket = Math.floor(clamped / 20)
  if (bucket !== lastBucket) {
    lastBucket = bucket
    playTick(540 + bucket * 55)
  }
}

function onPointerDown(e: PointerEvent) {
  dragging.value = true
  ;(e.currentTarget as HTMLElement)?.setPointerCapture?.(e.pointerId)
  setSplitFromClientX(e.clientX)
}

function onPointerMove(e: PointerEvent) {
  if (!dragging.value) return
  setSplitFromClientX(e.clientX)
}

function onPointerUp() {
  dragging.value = false
}

function jumpPreset(val: number) {
  splitPercent.value = val
  playTick(680)
}
</script>

<template>
  <div class="glass-card mt-8 overflow-hidden rounded-3xl p-5 sm:p-8">
    <div class="mb-5 flex flex-wrap items-center justify-between gap-3">
      <div>
        <div class="t-accent-text inline-flex items-center gap-2 text-xs font-bold uppercase tracking-wider">
          <HardDrive class="h-4 w-4" />
          STRM X 光透视对照 · 左右拖动滑杆看看差别
        </div>
        <h3 class="t-ink mt-1.5 text-xl font-bold sm:text-2xl">
          同一部 4K 原盘墙：云端存 <span class="text-rose-500">394 GB</span> vs 本地仅写 <span class="text-emerald-500">6.5 KB</span>
        </h3>
      </div>

      <div class="t-subbox t-border inline-flex items-center gap-1 rounded-full border p-1 text-[11px] font-semibold">
        <button
          type="button"
          class="rounded-full px-3 py-1 transition"
          :class="splitPercent > 75 ? 'cinema-gold-btn' : 't-body hover:t-ink'"
          @click="jumpPreset(86)"
        >
          看云端原片
        </button>
        <button
          type="button"
          class="rounded-full px-3 py-1 transition"
          :class="splitPercent >= 35 && splitPercent <= 65 ? 'cinema-gold-btn' : 't-body hover:t-ink'"
          @click="jumpPreset(52)"
        >
          50% 透视
        </button>
        <button
          type="button"
          class="rounded-full px-3 py-1 transition"
          :class="splitPercent < 25 ? 'cinema-gold-btn' : 't-body hover:t-ink'"
          @click="jumpPreset(14)"
        >
          看 .strm 磁盘
        </button>
      </div>
    </div>

    <!-- Draggable X-Ray Split Viewport -->
    <div
      ref="containerRef"
      data-cursor="DRAG X-RAY"
      class="t-border relative h-[410px] w-full cursor-ew-resize touch-none select-none overflow-hidden rounded-2xl border sm:h-[290px]"
      @pointerdown="onPointerDown"
      @pointermove="onPointerMove"
      @pointerup="onPointerUp"
      @pointercancel="onPointerUp"
    >
      <!-- BASE RIGHT LAYER: .strm Local Disk (Lean 68B pointers) -->
      <div class="absolute inset-0 flex flex-col justify-between bg-gradient-to-br from-emerald-950 via-[#0d1915] to-[#0a120f] p-3.5 text-white sm:p-6">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="inline-flex items-center gap-1.5 rounded-full border border-emerald-400/30 bg-emerald-500/15 px-2.5 py-1 text-[11px] font-semibold text-emerald-300 sm:px-3 sm:text-xs">
            <FileCode2 class="h-3.5 w-3.5 shrink-0" />
            本地挂载 /strm（经过 cloudautostrm 映射）
          </div>
          <span class="font-mono text-[11px] font-bold text-emerald-300 sm:text-xs">仅占 6.5 KB · 省下 99.99% 硬盘</span>
        </div>

        <div class="grid gap-1.5 sm:grid-cols-2 sm:gap-2.5">
          <div
            v-for="f in files"
            :key="f.name"
            class="flex items-center justify-between rounded-xl border border-emerald-400/20 bg-black/35 px-3 py-2 text-[11px] sm:px-3.5 sm:py-2.5 sm:text-xs"
          >
            <div class="flex min-w-0 items-center gap-2">
              <FileCode2 class="h-3.5 w-3.5 shrink-0 text-emerald-400" />
              <span class="truncate font-mono text-emerald-100">{{ f.name }}.strm</span>
            </div>
            <span class="ml-2 shrink-0 rounded bg-emerald-500/20 px-2 py-0.5 font-mono text-[10px] font-bold text-emerald-300 sm:text-[11px]">
              {{ f.strmSize }}
            </span>
          </div>
        </div>

        <div class="space-y-1.5">
          <div class="flex flex-wrap items-center justify-between gap-1 text-[10px] text-emerald-200 sm:text-[11px]">
            <span>本地 NAS / VPS 空间占用（Emby 照样扫出完整海报墙）</span>
            <span class="font-mono font-bold text-emerald-300">0.001% / 小鸡 10G 盘也装下万部剧</span>
          </div>
          <div class="h-2 w-full overflow-hidden rounded-full bg-white/10">
            <div class="h-full w-[4%] rounded-full bg-gradient-to-r from-emerald-400 to-teal-300" />
          </div>
        </div>
      </div>

      <!-- TOP LEFT LAYER (Clipped): Cloud Drive Raw Heavy Blobs -->
      <div
        class="absolute inset-0 flex flex-col justify-between bg-gradient-to-br from-[#231416] via-[#1b1214] to-[#120e10] p-3.5 text-white sm:p-6"
        :style="{ clipPath: `inset(0 ${100 - splitPercent}% 0 0)` }"
      >
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="inline-flex items-center gap-1.5 rounded-full border border-rose-400/35 bg-rose-500/20 px-2.5 py-1 text-[11px] font-semibold text-rose-200 sm:px-3 sm:text-xs">
            <Film class="h-3.5 w-3.5 shrink-0" />
            网盘原盘视角（若全部下载回本地）
          </div>
          <span class="font-mono text-[11px] font-bold text-rose-300 sm:text-xs">累计体积 394.0 GB</span>
        </div>

        <div class="grid gap-1.5 sm:grid-cols-2 sm:gap-2.5">
          <div
            v-for="f in files"
            :key="f.name"
            class="flex items-center justify-between rounded-xl border border-rose-400/25 bg-black/40 px-3 py-2 text-[11px] sm:px-3.5 sm:py-2.5 sm:text-xs"
          >
            <div class="flex min-w-0 items-center gap-2">
              <Film class="h-3.5 w-3.5 shrink-0 text-rose-300" />
              <span class="truncate font-mono text-rose-100">{{ f.name }}</span>
            </div>
            <span class="ml-2 shrink-0 rounded bg-rose-500/25 px-2 py-0.5 font-mono text-[10px] font-bold text-rose-200 sm:text-[11px]">
              {{ f.cloudSize }}
            </span>
          </div>
        </div>

        <div class="space-y-1.5">
          <div class="flex flex-wrap items-center justify-between gap-1 text-[10px] text-rose-200 sm:text-[11px]">
            <span>传统下载本地占用（买硬盘 + 下载等待）</span>
            <span class="font-mono font-bold text-rose-300">94% 告警 · 4 部剧集就能塞满一块 500G 盘</span>
          </div>
          <div class="h-2 w-full overflow-hidden rounded-full bg-white/10">
            <div class="h-full w-[94%] rounded-full bg-gradient-to-r from-amber-500 to-rose-500" />
          </div>
        </div>
      </div>

      <!-- Glowing Vertical X-Ray Divider Line + Handle -->
      <div
        class="pointer-events-none absolute inset-y-0 z-10 w-[2px] -translate-x-1/2 bg-gradient-to-b from-[#f3d999] via-white to-emerald-400 shadow-[0_0_18px_rgba(243,217,153,0.9)]"
        :style="{ left: `${splitPercent}%` }"
      >
        <div class="absolute top-1/2 left-1/2 flex h-10 w-10 -translate-x-1/2 -translate-y-1/2 items-center justify-center rounded-full border border-white/60 bg-[#111315]/95 text-[#f3d999] shadow-xl">
          <MoveHorizontal class="h-4 w-4" />
        </div>
      </div>
    </div>
  </div>
</template>
