<script setup lang="ts">
import { ref, computed } from 'vue'
import { Cloud, Server, Tv, ShieldCheck, Zap, ArrowRight } from 'lucide-vue-next'
import { useSiteExperience } from '../composables/useSiteExperience'

const { playSwitch } = useSiteExperience()
const mode = ref<'true302' | 'proxy8m'>('true302')

function setMode(next: 'true302' | 'proxy8m') {
  if (mode.value !== next) {
    mode.value = next
    playSwitch(next === 'true302')
  }
}

const stats = computed(() => {
  if (mode.value === 'true302') {
    return {
      title: '天翼 / 115 / 139 / 123 / 阿里：真 302 直连光路',
      nasLoad: '0 MB/s（只发一次 1.2 KB 307 跳转）',
      speed: '单流 38 MB/s · 4 路并发 108 MB/s',
      security: 'CDN 直达播放器，不占家庭上传和 VPS 流量包',
      badge: 'HTTP 307 BYPASS',
    }
  }
  return {
    title: '夸克 / UC / 光鸭：8 MiB 有界窗口安全反代光路',
    nasLoad: '~14.8 MB/s（8 MiB 分块循环拉流）',
    speed: '实测 ~13–16 MB/s + 片头 2M/片尾 1M 秒开',
    security: '账号 Cookie 死锁在本地容器，绝不漏给外网播放器',
    badge: '8 MiB WINDOW PROXY',
  }
})
</script>

<template>
  <div class="glass-card mt-10 overflow-hidden rounded-3xl p-5 sm:p-7">
    <div class="t-border flex flex-wrap items-center justify-between gap-3 border-b pb-4">
      <div>
        <div class="t-accent-text inline-flex items-center gap-2 text-xs font-bold uppercase tracking-wider">
          <Zap class="h-4 w-4" />
          LIVE STREAM TOPOLOGY · 点选切换查看视频流到底怎么走
        </div>
        <h3 class="t-ink mt-1 text-lg font-bold sm:text-xl">{{ stats.title }}</h3>
      </div>

      <div class="t-subbox t-border inline-flex w-full flex-wrap justify-center gap-1 rounded-2xl border p-1 text-[11px] font-semibold sm:w-auto sm:rounded-full sm:text-xs">
        <button
          type="button"
          data-cursor="302 BYPASS"
          class="flex-1 rounded-xl px-3 py-1.5 transition sm:flex-initial sm:rounded-full sm:px-4"
          :class="mode === 'true302' ? 'cinema-gold-btn' : 't-body hover:t-ink'"
          @click="setMode('true302')"
        >
          真 302 直连
        </button>
        <button
          type="button"
          data-cursor="8M PROXY"
          class="flex-1 rounded-xl px-3 py-1.5 transition sm:flex-initial sm:rounded-full sm:px-4"
          :class="mode === 'proxy8m' ? 'cinema-gold-btn' : 't-body hover:t-ink'"
          @click="setMode('proxy8m')"
        >
          8M 窗口反代
        </button>
      </div>
    </div>

    <!-- 3-Node Optical Topology Diagram -->
    <div class="relative mt-6 grid items-center gap-4 lg:grid-cols-11">
      <!-- Node 1: Cloud CDN -->
      <div class="t-subbox t-border relative rounded-2xl border p-4 lg:col-span-3">
        <div class="flex items-center gap-2.5">
          <div class="flex h-10 w-10 items-center justify-center rounded-xl bg-gradient-to-br from-sky-500 to-blue-600 text-white shadow-md">
            <Cloud class="h-5 w-5" />
          </div>
          <div>
            <div class="t-ink text-sm font-bold">网盘官方 CDN</div>
            <div class="t-muted font-mono text-[11px]">{{ mode === 'true302' ? '189 / 115 / 139 / 阿里' : '夸克 / UC / 光鸭' }}</div>
          </div>
        </div>
        <div class="t-muted mt-3 font-mono text-[11px]">
          {{ mode === 'true302' ? '返回临时签名直链（约 15–60 分钟有效）' : '校验会话 Cookie · 开放 Range 易限速' }}
        </div>
      </div>

      <!-- Path Visual -->
      <div class="relative flex flex-col items-center justify-center gap-2 py-2 lg:col-span-5">
        <!-- Middle Bridge Card (cloudautostrm) -->
        <div class="t-subbox-alt t-border relative z-10 flex w-full max-w-sm items-center justify-between gap-3 rounded-2xl border px-4 py-3 shadow-sm">
          <div class="flex items-center gap-2.5">
            <div class="flex h-9 w-9 items-center justify-center rounded-xl bg-gradient-to-br from-emerald-600 to-teal-700 text-white">
              <Server class="h-4 w-4" />
            </div>
            <div>
              <div class="t-ink text-xs font-bold">cloudautostrm /dl2/</div>
              <div class="t-muted font-mono text-[10px]">
                {{ mode === 'true302' ? '只回复 HTTP 307 跳转指令' : '切片为 8 MiB 连续安全流 + Cookie 锁' }}
              </div>
            </div>
          </div>
          <span
            class="shrink-0 rounded-full px-2 py-0.5 font-mono text-[10px] font-bold"
            :class="mode === 'true302' ? 'bg-amber-500/15 text-amber-600 dark:text-[#f3d999]' : 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'"
          >
            {{ stats.badge }}
          </span>
        </div>

        <!-- Animated Bypass Arc (only highlighted in true302 mode!) -->
        <div class="relative w-full px-2">
          <svg viewBox="0 0 500 68" class="h-16 w-full overflow-visible" fill="none">
            <defs>
              <linearGradient id="topoDirectGrad" x1="0%" y1="0%" x2="100%" y2="0%">
                <stop offset="0%" stop-color="#0ea5e9" />
                <stop offset="50%" stop-color="#f59e0b" />
                <stop offset="100%" stop-color="#10b981" />
              </linearGradient>
            </defs>

            <!-- Direct Bypass Highway Curve (CDN -> Emby bypassing NAS) -->
            <path
              id="bypassCurve"
              d="M 15 12 Q 250 76 485 12"
              :stroke="mode === 'true302' ? 'url(#topoDirectGrad)' : 'rgba(148,163,184,0.22)'"
              :stroke-width="mode === 'true302' ? 3.5 : 1.5"
              stroke-dasharray="6 5"
              stroke-linecap="round"
            />
            <circle v-if="mode === 'true302'" r="5" fill="#f59e0b">
              <animateMotion dur="1.4s" repeatCount="indefinite" path="M 15 12 Q 250 76 485 12" />
            </circle>
            <circle v-if="mode === 'true302'" r="4" fill="#10b981">
              <animateMotion dur="1.4s" begin="0.7s" repeatCount="indefinite" path="M 15 12 Q 250 76 485 12" />
            </circle>

            <!-- Proxy Tunnel Through Server Curve (highlighted in proxy8m mode!) -->
            <line
              x1="20"
              y1="10"
              x2="480"
              y2="10"
              :stroke="mode === 'proxy8m' ? '#10b981' : 'rgba(148,163,184,0.25)'"
              :stroke-width="mode === 'proxy8m' ? 3 : 1.2"
              stroke-dasharray="4 4"
            />
            <rect v-if="mode === 'proxy8m'" width="14" height="7" rx="3" fill="#10b981" y="6.5">
              <animate attributeName="x" from="20" to="468" dur="1.7s" repeatCount="indefinite" />
            </rect>
            <rect v-if="mode === 'proxy8m'" width="14" height="7" rx="3" fill="#f59e0b" y="6.5">
              <animate attributeName="x" from="20" to="468" dur="1.7s" begin="0.85s" repeatCount="indefinite" />
            </rect>
          </svg>
          <div class="t-muted -mt-2 flex items-center justify-center gap-1.5 text-center font-mono text-[10px] font-semibold">
            <ArrowRight class="h-3 w-3 text-emerald-600" />
            <span v-if="mode === 'true302'">大文件视频流直接绕过 NAS，走下方金色直连高速路冲进电视</span>
            <span v-else>8 MiB 数据块安全队列经本地容器转发，保护网盘 Cookie 不外泄</span>
          </div>
        </div>
      </div>

      <!-- Node 3: Player (Emby / Jellyfin / Infuse) -->
      <div class="t-subbox t-border rounded-2xl border p-4 lg:col-span-3">
        <div class="flex items-center gap-2.5">
          <div class="flex h-10 w-10 items-center justify-center rounded-xl bg-gradient-to-br from-emerald-500 to-green-700 text-white shadow-md">
            <Tv class="h-5 w-5" />
          </div>
          <div>
            <div class="t-ink text-sm font-bold">客厅电视 / Infuse</div>
            <div class="t-muted font-mono text-[11px]">Emby · 飞牛影视 · Kodi</div>
          </div>
        </div>
        <div class="t-muted mt-3 font-mono text-[11px]">
          {{ mode === 'true302' ? '4K 蓝光原盘满带宽直接起播，拖动不卡顿' : '首屏 2M 内存预缓 + 快进按需拉块，稳跑百兆以上宽带' }}
        </div>
      </div>
    </div>

    <!-- Bottom Telemetry Strip -->
    <div class="t-border mt-5 grid gap-3 border-t pt-4 text-xs sm:grid-cols-3">
      <div class="t-subbox t-border rounded-xl border px-3.5 py-2.5">
        <div class="t-muted text-[10px] font-semibold uppercase tracking-wider">NAS / VPS 流量占用</div>
        <div class="t-ink mt-0.5 font-mono font-bold">{{ stats.nasLoad }}</div>
      </div>
      <div class="t-subbox t-border rounded-xl border px-3.5 py-2.5">
        <div class="t-muted text-[10px] font-semibold uppercase tracking-wider">实测拉流吞吐</div>
        <div class="t-accent-text mt-0.5 font-mono font-bold">{{ stats.speed }}</div>
      </div>
      <div class="t-subbox t-border flex items-center gap-2 rounded-xl border px-3.5 py-2.5">
        <ShieldCheck class="h-4 w-4 shrink-0 text-emerald-600" />
        <span class="t-body font-medium">{{ stats.security }}</span>
      </div>
    </div>
  </div>
</template>
