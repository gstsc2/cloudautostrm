<script setup lang="ts">
import { ref } from 'vue'
import { Check, X, ShieldAlert, Zap, Cloud } from 'lucide-vue-next'
import { CLOUD_DRIVES } from '../data/siteData'
import DriveTopologySandbox from './DriveTopologySandbox.vue'

const filterMode = ref<'all' | 'true302' | 'proxy8m' | 'auth' | 'checkin'>('all')

const filteredDrives = ref(CLOUD_DRIVES)
function setFilter(mode: typeof filterMode.value) {
  filterMode.value = mode
  if (mode === 'all') filteredDrives.value = CLOUD_DRIVES
  else if (mode === 'true302') filteredDrives.value = CLOUD_DRIVES.filter((d) => d.playMode === 'true302')
  else if (mode === 'proxy8m') filteredDrives.value = CLOUD_DRIVES.filter((d) => d.playMode === 'proxy8m')
  else if (mode === 'auth') filteredDrives.value = CLOUD_DRIVES.filter((d) => d.authMode.includes('扫码') || d.authMode.includes('短信'))
  else filteredDrives.value = CLOUD_DRIVES.filter((d) => d.checkin)
}
</script>

<template>
  <section id="drives" class="t-border theme-band-soft relative scroll-mt-20 overflow-hidden border-y py-24 backdrop-blur-[2px] lg:py-32">
    <div class="pointer-events-none absolute -top-24 left-1/4 h-96 w-96 rounded-full bg-emerald-400/14 blur-[110px]" />
    <div class="pointer-events-none absolute bottom-0 right-1/5 h-96 w-96 rounded-full bg-amber-400/14 blur-[110px]" />

    <div class="relative mx-auto max-w-7xl px-4 sm:px-6 lg:px-8">
      <div class="mx-auto max-w-3xl text-center">
        <div class="t-subbox-alt t-border t-body mb-4 inline-flex items-center gap-2 rounded-full border px-3.5 py-1 text-xs font-medium uppercase tracking-wider shadow-2xs">
          <span class="h-1.5 w-1.5 rounded-full bg-emerald-500" />
          10 CLOUD DRIVES · 支持网盘与播放方式说明
        </div>
        <h2 class="apple-display t-ink text-3xl sm:text-5xl">
          支持 10 家网盘<br />
          <span class="apple-gradient-text">能做 302 和只能走代理，提前说清楚</span>
        </h2>
        <p class="t-muted mt-4 text-base leading-relaxed">
          各家网盘接口限制不一样，不瞎吹都能跑满百兆。下面这张图和表按实际能用的能力标出来，你按手里有的账号挑着存就行。
        </p>
      </div>

      <!-- Interactive 3-Node Optical Stream Topology Sandbox -->
      <DriveTopologySandbox />

      <div class="mt-8 grid gap-4 md:grid-cols-2">
        <div class="glass-card rounded-2xl p-6">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <span class="inline-flex items-center gap-2 text-sm font-bold text-amber-600 dark:text-[#f3d999]">
              <Zap class="h-4 w-4" />
              5 盘真 302 直连（流量不经服务器）
            </span>
            <span class="rounded-full border border-amber-500/30 bg-amber-500/12 px-2.5 py-0.5 font-mono text-[11px] font-semibold text-amber-700 dark:text-[#f3d999]">
              189 · 115 · 139 · 123 · 阿里
            </span>
          </div>
          <p class="t-body mt-3 text-sm leading-relaxed">
            播放器发起请求后，自研 <code class="t-subbox rounded px-1.5 py-0.5 font-mono text-xs font-semibold text-amber-700 dark:text-[#f3d999]">/dl2/</code> 直接返回 <strong class="t-ink">HTTP 307 直链</strong>，视频流由网盘 CDN 直达播放端。<strong class="t-accent-text">天翼云盘实测单流 38 MB/s、4 路并发 108 MB/s</strong>，115 同步支持纯 Python 4.0 原生秒传。
          </p>
        </div>

        <div class="glass-card rounded-2xl p-6">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <span class="t-accent-text inline-flex items-center gap-2 text-sm font-bold">
              <Cloud class="h-4 w-4" />
              3 盘 8 MiB 满速窗口反代（Cookie 安全隔离）
            </span>
            <span class="t-badge-accent rounded-full border px-2.5 py-0.5 font-mono text-[11px] font-semibold">
              夸克 · UC · 光鸭
            </span>
          </div>
          <p class="t-body mt-3 text-sm leading-relaxed">
            夸克/UC CDN 直链绑定账号会话 Cookie，无法纯 302 裸连。<code class="t-subbox t-accent-text rounded px-1.5 py-0.5 font-mono text-xs font-semibold">/dl2/</code> 自动将其无界 Range 改写为 <strong class="t-ink">8 MiB 有界窗口流式循环</strong>（绕开 100 KB/s 限速，实测 ~13–16 MB/s），叠加片头 2 MiB/片尾 1 MiB 快缓实现拖拽秒播。
          </p>
        </div>
      </div>

      <div class="mt-10 flex flex-wrap items-center justify-center gap-2">
        <button
          v-for="tab in [
            { id: 'all', label: '全部 10 大网盘' },
            { id: 'true302', label: '真 302 直连 (5)' },
            { id: 'proxy8m', label: '8M 窗口流式反代 (3)' },
            { id: 'auth', label: '支持扫码 / 短信登录 (8)' },
            { id: 'checkin', label: '支持每日签到 (4)' },
          ]"
          :key="tab.id"
          type="button"
          class="rounded-full px-4 py-1.5 text-xs font-medium transition"
          :class="
            filterMode === tab.id
              ? 'cinema-gold-btn font-semibold'
              : 't-subbox-alt t-body t-border border hover:border-emerald-600/35 hover:t-ink'
          "
          @click="setFilter(tab.id as typeof filterMode)"
        >
          {{ tab.label }}
        </button>
      </div>

      <div class="mt-8 grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
        <div
          v-for="drive in filteredDrives"
          :key="drive.key"
          class="glass-card glass-card-hover relative flex flex-col justify-between overflow-hidden rounded-2xl p-5 pt-6"
        >
          <div class="absolute inset-x-0 top-0 h-1 bg-gradient-to-r" :class="drive.gradient" />
          <div
            class="pointer-events-none absolute -right-10 -top-10 h-28 w-28 rounded-full bg-gradient-to-br opacity-15 blur-2xl"
            :class="drive.gradient"
          />

          <div>
            <div class="flex items-start justify-between gap-3">
              <div class="flex items-center gap-3">
                <div
                  class="flex h-10 w-10 items-center justify-center rounded-xl bg-gradient-to-br text-xs font-bold text-white shadow-md"
                  :class="drive.gradient"
                >
                  {{ drive.short }}
                </div>
                <div>
                  <h3 class="t-ink text-base font-bold">{{ drive.name }}</h3>
                  <div class="t-muted font-mono text-[11px] font-medium">{{ drive.key }}</div>
                </div>
              </div>

              <span
                class="rounded-full border px-2.5 py-0.5 text-[11px] font-semibold"
                :class="
                  drive.playMode === 'true302'
                    ? 'border-amber-500/30 bg-amber-500/12 text-amber-700 dark:text-[#f3d999]'
                    : drive.playMode === 'proxy8m'
                      ? 't-badge-accent'
                      : 't-subbox t-muted t-border'
                "
              >
                {{ drive.playMode === 'true302' ? '真 302' : drive.playMode === 'proxy8m' ? '8M 反代' : '转存/签到' }}
              </span>
            </div>

            <p class="t-body mt-3 text-xs leading-relaxed">{{ drive.note }}</p>
          </div>

          <div class="t-border mt-4 space-y-2 border-t pt-3.5 text-[11px]">
            <div class="t-body flex items-center justify-between">
              <span class="t-muted">登录方式</span>
              <span class="t-ink text-right font-semibold">{{ drive.authMode }}</span>
            </div>
            <div class="t-body flex items-center justify-between">
              <span class="t-muted">播放链路</span>
              <span class="t-accent-text text-right font-semibold">{{ drive.playLabel }}</span>
            </div>
            <div class="t-body flex items-center justify-between">
              <span class="t-muted">能力标记</span>
              <div class="flex items-center gap-2.5">
                <span class="inline-flex items-center gap-1 font-medium" :class="drive.checkin ? 't-accent-text' : 'opacity-40'">
                  <Check v-if="drive.checkin" class="h-3 w-3" /><X v-else class="h-3 w-3" />签到
                </span>
                <span class="inline-flex items-center gap-1 font-medium" :class="drive.cas ? 't-accent-text' : 'opacity-40'">
                  <Check v-if="drive.cas" class="h-3 w-3" /><X v-else class="h-3 w-3" />CAS
                </span>
                <span class="inline-flex items-center gap-1 font-medium" :class="drive.strm ? 't-accent-text' : 'opacity-40'">
                  <Check v-if="drive.strm" class="h-3 w-3" /><X v-else class="h-3 w-3" />STRM
                </span>
              </div>
            </div>
            <div class="t-subbox t-border t-muted flex items-start gap-1.5 rounded-lg border px-2.5 py-1.5 text-[10px]">
              <ShieldAlert class="mt-0.5 h-3 w-3 shrink-0 text-amber-600 dark:text-[#e6bf73]" />
              <span>{{ drive.deleteSemantics }}</span>
            </div>
          </div>
        </div>
      </div>
    </div>
  </section>
</template>
