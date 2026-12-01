<script setup lang="ts">
import { ref, computed } from 'vue'
import { Link2, Send, Magnet, ArrowRight, Film, HardDrive, Tv, Play, Activity } from 'lucide-vue-next'

type SourceId = 'share' | 'tg' | 'magnet'
type DrivePlayId = '189' | 'quark'

const sourceId = ref<SourceId>('share')
const drivePlayId = ref<DrivePlayId>('189')
const cardRef = ref<HTMLElement | null>(null)
const rotX = ref(0)
const rotY = ref(0)
const glareX = ref(50)
const glareY = ref(50)
const hovering = ref(false)

const sources = [
  {
    id: 'share' as SourceId,
    label: '贴个分享链接',
    icon: Link2,
    input: 'pan.quark.cn/s/8f3a... (庆余年第二季 4K · 42.6 GB)',
    organize: '电视剧/国产剧/庆余年 (2019)/Season 02/庆余年.S02E01.mkv',
    strmPath: '/strm/电视剧/国产剧/庆余年 (2019)/Season 02/庆余年.S02E01.strm',
  },
  {
    id: 'tg' as SourceId,
    label: 'TG 频道自动抓链',
    icon: Send,
    input: '[MTProto 监听] 沙丘2.2024.2160p.HDR.mkv (18.4 GB)',
    organize: '电影/外语电影/沙丘2 (2024)/沙丘2 (2024).mkv',
    strmPath: '/strm/电影/外语电影/沙丘2 (2024)/沙丘2 (2024).strm',
  },
  {
    id: 'magnet' as SourceId,
    label: '115 磁力订阅离线',
    icon: Magnet,
    input: '[Torznab / 聚影] 葬送的芙莉莲 S01 全集 · 已滤除广告',
    organize: '电视剧/日番/葬送的芙莉莲 (2023)/Season 01/葬送的芙莉莲.S01E01.mkv',
    strmPath: '/strm/电视剧/日番/葬送的芙莉莲 (2023)/Season 01/葬送的芙莉莲.S01E01.strm',
  },
]

const currentSource = computed(() => sources.find((s) => s.id === sourceId.value) ?? sources[0])

const playInfo = computed(() => {
  if (drivePlayId.value === '189') {
    return {
      label: '天翼 189 · 真 302',
      prefix: '/dl2/189/...',
      speed: '单流 38 MB/s · 4 路 108 MB/s',
      meterWidth: '94%',
      latency: '28 ms',
      desc: '服务器只回一个 307 直链，流量不走 NAS，4K 原盘直接拉满。',
    }
  }
  return {
    label: '夸克 · 8M 窗口代理',
    prefix: '/dl2/quark/...',
    speed: '13~16 MB/s 稳播（片头 2M 内存快缓）',
    meterWidth: '62%',
    latency: '46 ms',
    desc: '8 MiB 切片避开 CDN 限速，Cookie 留在本地不外泄。',
  }
})

function onMouseMove(e: MouseEvent) {
  const el = cardRef.value
  if (!el) return
  const rect = el.getBoundingClientRect()
  const px = (e.clientX - rect.left) / rect.width
  const py = (e.clientY - rect.top) / rect.height
  hovering.value = true
  rotY.value = (px - 0.5) * 7
  rotX.value = -(py - 0.5) * 5.5
  glareX.value = px * 100
  glareY.value = py * 100
}

function onMouseLeave() {
  hovering.value = false
  rotX.value = 0
  rotY.value = 0
}
</script>

<template>
  <div class="mx-auto w-full max-w-6xl">
    <div
      ref="cardRef"
      class="glass-card relative overflow-hidden rounded-3xl p-4 text-left transition-transform duration-300 ease-out sm:p-7"
      :style="{
        transform: rotX !== 0 || rotY !== 0 ? `perspective(1400px) rotateX(${rotX}deg) rotateY(${rotY}deg)` : undefined,
      }"
      @mousemove="onMouseMove"
      @mouseleave="onMouseLeave"
    >
      <div
        class="pointer-events-none absolute inset-0 transition-opacity duration-300"
        :class="hovering ? 'opacity-100' : 'opacity-0'"
        :style="{
          background: `radial-gradient(520px circle at ${glareX}% ${glareY}%, rgba(21, 128, 61, 0.09), rgba(230, 191, 115, 0.06) 40%, transparent 72%)`,
        }"
      />

      <div class="t-border relative flex flex-wrap items-center justify-between gap-2.5 border-b pb-4">
        <div class="flex flex-wrap items-center gap-1.5">
          <span class="t-body mr-1 inline-flex items-center gap-1.5 text-xs font-semibold">
            <span class="h-2 w-2 rounded-full bg-emerald-500 animate-pulse" />
            点选片源互动体验：
          </span>
          <button
            v-for="s in sources"
            :key="s.id"
            type="button"
            data-cursor="SWITCH INPUT"
            class="inline-flex items-center gap-1.5 rounded-full px-3.5 py-1.5 text-xs font-medium transition"
            :class="
              sourceId === s.id
                ? 'cinema-gold-btn font-semibold'
                : 't-subbox t-body t-border border hover:border-emerald-600/40 hover:t-ink'
            "
            @click="sourceId = s.id"
          >
            <component :is="s.icon" class="h-3.5 w-3.5" />
            {{ s.label }}
          </button>
        </div>

        <div class="t-subbox t-border flex items-center gap-1 rounded-full border p-1 text-[11px]">
          <button
            type="button"
            data-cursor="TRUE 302"
            class="rounded-full px-3 py-0.5 font-semibold transition"
            :class="drivePlayId === '189' ? 't-subbox-alt t-accent-text shadow-sm' : 't-muted hover:t-ink'"
            @click="drivePlayId = '189'"
          >
            天翼 302
          </button>
          <button
            type="button"
            data-cursor="8M PROXY"
            class="rounded-full px-3 py-0.5 font-semibold transition"
            :class="drivePlayId === 'quark' ? 't-subbox-alt text-amber-600 dark:text-[#f3d999] shadow-sm' : 't-muted hover:t-ink'"
            @click="drivePlayId = 'quark'"
          >
            夸克代理
          </button>
        </div>
      </div>

      <div class="relative mt-5 grid gap-3 lg:grid-cols-11 lg:items-center">
        <div class="t-subbox t-border min-w-0 rounded-2xl border p-3.5 sm:p-4 lg:col-span-3">
          <div class="flex flex-wrap items-center justify-between gap-1 text-[11px] font-semibold text-amber-700 dark:text-[#f3d999]">
            <span class="inline-flex items-center gap-1.5"><Film class="h-3.5 w-3.5 shrink-0" />1. 拿到片源（留网盘）</span>
            <span class="t-muted font-mono text-[9px]">IN</span>
          </div>
          <div class="t-ink mt-2 break-all font-mono text-[11px] leading-relaxed font-medium">
            {{ currentSource.input }}
          </div>
        </div>

        <div class="relative hidden items-center justify-center lg:flex">
          <div class="t-border h-[1px] w-full border-t" />
          <span class="animate-packet-flow absolute h-1.5 w-3 rounded-full bg-emerald-500" />
          <ArrowRight class="t-accent-text relative h-4 w-4" />
        </div>

        <div class="t-subbox t-border min-w-0 rounded-2xl border p-3.5 sm:p-4 lg:col-span-3">
          <div class="t-accent-text flex flex-wrap items-center justify-between gap-1 text-[11px] font-semibold">
            <span class="inline-flex items-center gap-1.5"><HardDrive class="h-3.5 w-3.5 shrink-0" />2. 整理与 .strm</span>
            <span class="t-badge-accent shrink-0 rounded border px-1.5 py-0.5 font-mono text-[10px] font-semibold">68 Bytes</span>
          </div>
          <div class="t-ink mt-2 truncate font-mono text-[11px] font-medium" :title="currentSource.organize">
            {{ currentSource.organize }}
          </div>
          <div class="t-muted mt-1 truncate font-mono text-[10px]" :title="currentSource.strmPath">
            本地只写：{{ currentSource.strmPath }}
          </div>
        </div>

        <div class="relative hidden items-center justify-center lg:flex">
          <div class="t-border h-[1px] w-full border-t" />
          <span class="animate-packet-flow absolute h-1.5 w-3 rounded-full bg-amber-500" style="animation-delay: 0.7s;" />
          <ArrowRight class="t-accent-text relative h-4 w-4" />
        </div>

        <div class="t-badge-accent min-w-0 rounded-2xl border p-3.5 sm:p-4 lg:col-span-3">
          <div class="t-ink flex flex-wrap items-center justify-between gap-1.5 text-[11px] font-semibold">
            <span class="inline-flex items-center gap-1.5"><Tv class="t-accent-text h-3.5 w-3.5 shrink-0" />3. Emby 点播</span>
            <span class="t-subbox-alt t-ink inline-flex shrink-0 items-center gap-1 rounded-full px-2 py-0.5 text-[10px] font-semibold shadow-xs">
              <Play class="h-2.5 w-2.5 fill-current" /> {{ playInfo.label }}
            </span>
          </div>
          <div class="t-ink mt-2 flex items-center justify-between font-mono text-[11px] font-bold">
            <span>{{ playInfo.speed }}</span>
            <span class="t-accent-text inline-flex items-center gap-1 text-[10px]">
              <Activity class="h-3 w-3" /> {{ playInfo.latency }}
            </span>
          </div>
          <div class="mt-2 h-1.5 w-full overflow-hidden rounded-full bg-slate-500/20">
            <div
              class="h-full rounded-full bg-gradient-to-r from-emerald-600 via-emerald-400 to-amber-500 transition-all duration-500"
              :style="{ width: playInfo.meterWidth }"
            />
          </div>
          <p class="t-body mt-2 text-[11px] leading-relaxed">{{ playInfo.desc }}</p>
        </div>
      </div>
    </div>
  </div>
</template>
