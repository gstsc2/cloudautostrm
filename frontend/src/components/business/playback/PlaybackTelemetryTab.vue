<script setup lang="ts">
/**
 * 302 播放遥测看板（KPI + 铺片与出口 IP 占用 + 趋势图 + 热点榜 + 多维筛选播放记录明细）。
 */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { ArrowUpRight, BarChart3, ChevronDown, ChevronUp, Flame, RefreshCw, Shield, Sprout } from 'lucide-vue-next'

import { http } from '@/api/http'
import {
  purgePlaybackRecords,
  type PlaybackRecord,
  type PlaybackSeedingDashboard,
  type PlaybackStats,
} from '@/api/extensionsHub'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { useToast } from '@/composables/useToast'
import { TASK_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatTime } from '@/lib/monitorOrganize'
import { diagnosePlaybackRecord, playbackMessage, proxyModeLabel, type PlaybackDiagnosis } from '@/lib/playbackDiagnosis'
import { useAuthStore } from '@/stores/auth'
import { driveTypeLabel } from '@/utils/driveType'

const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const { toast } = useToast()
const { confirm: confirmDialog } = useConfirmDialog()

const loading = ref(false)
const playbackWindowHours = ref<number>(24)
const playbackRecords = ref<PlaybackRecord[]>([])
const playbackStats = ref<PlaybackStats | null>(null)
const seedingDashboard = ref<PlaybackSeedingDashboard | null>(null)
const seedingRankView = ref<'target' | 'source'>('target')
const playbackPage = ref(1)
const playbackPageSize = ref(50)
const playbackTotal = ref(0)
const expandedDiagIds = ref<Record<number, boolean>>({})

const decoratedRecords = computed(() =>
  playbackRecords.value.map((record) => ({
    record,
    diagnosis: diagnosePlaybackRecord(record),
  })),
)

function isDiagExpanded(id: number): boolean {
  return Boolean(expandedDiagIds.value[id])
}

function toggleDiag(id: number) {
  expandedDiagIds.value = {
    ...expandedDiagIds.value,
    [id]: !expandedDiagIds.value[id],
  }
}

function diagPillClass(tone: PlaybackDiagnosis['tone']): string {
  if (tone === 'rose') return 'border-rose-500/35 bg-rose-500/12 text-rose-700 dark:text-rose-300'
  if (tone === 'amber') return 'border-amber-500/35 bg-amber-500/12 text-amber-800 dark:text-amber-200'
  if (tone === 'sky') return 'border-sky-500/35 bg-sky-500/12 text-sky-700 dark:text-sky-300'
  return 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.5)] text-[hsl(var(--muted-foreground))]'
}

function diagPanelClass(tone: PlaybackDiagnosis['tone']): string {
  if (tone === 'rose') return 'border-rose-500/30 bg-rose-500/[0.06]'
  if (tone === 'amber') return 'border-amber-500/30 bg-amber-500/[0.06]'
  if (tone === 'sky') return 'border-sky-500/30 bg-sky-500/[0.06]'
  return 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)]'
}

// 明细多维筛选（支持播种大盘点击一键下钻）
const filterProxyMode = ref<string>('')
const filterSeeded = ref<string>('')
const filterCacheHit = ref<string>('')
const filterAccount = ref<string>('')
const filterSourceAccount = ref<string>('')

const WINDOW_OPTIONS = [
  { h: 24, t: '24小时' },
  { h: 168, t: '7天' },
  { h: 720, t: '30天' },
]

const currentWindowLabel = computed(
  () => WINDOW_OPTIONS.find((o) => o.h === playbackWindowHours.value)?.t || `${playbackWindowHours.value}小时`,
)
const trendPoints = computed(() => playbackStats.value?.trend || [])
const trendMax = computed(() => Math.max(1, ...trendPoints.value.map((p) => p.total)))
const hotItems = computed(() => playbackStats.value?.hot_items || [])
const hotMaxPlays = computed(() => Math.max(1, ...hotItems.value.map((h) => h.plays)))
const clientEntries = computed(() => Object.entries(playbackStats.value?.by_client || {}))
const driveEntries = computed(() => Object.entries(playbackStats.value?.by_drive || {}))

const activeSeedingRanks = computed(() => {
  const dash = seedingDashboard.value
  if (!dash) return []
  if (seedingRankView.value === 'source') {
    return dash.by_source.map((s) => ({
      key: `src:${s.source_name}`,
      name: s.source_name,
      drive: s.drive,
      total: s.total,
      success: s.success,
      failed: s.failed,
      ratio: s.ratio,
      last_at: s.last_at,
    }))
  }
  return dash.by_target.map((t) => ({
    key: `tgt:${t.drive}:${t.account_name}`,
    name: t.account_name,
    drive: t.drive,
    total: t.total,
    success: t.success,
    failed: t.failed,
    ratio: t.ratio,
    last_at: t.last_at,
  }))
})

const maxSeedingRankTotal = computed(() => Math.max(1, ...activeSeedingRanks.value.map((x) => x.total)))
const writeBudgetEntries = computed(() => {
  const snap = seedingDashboard.value?.write_budget_snapshot
  if (!snap || !snap.accounts) return []
  return Object.entries(snap.accounts)
    .map(([name, st]) => ({
      key: name,
      name: st.account_name || (/^\d+$/.test(name) ? `账号 #${name}` : name),
      min: Number(st.last_minute_attempts || 0),
      hour: Number(st.last_hour_attempts || 0),
      created: Number(st.replicas_created_total || 0),
      rejected: Number(st.rejected_total || 0),
    }))
    .filter((x) => x.min > 0 || x.hour > 0 || x.created > 0 || x.rejected > 0)
    .sort((a, b) => b.rejected - a.rejected || b.hour - a.hour)
})
const writeBudgetHasRejections = computed(() => writeBudgetEntries.value.some((x) => x.rejected > 0))
const hasActiveRecordFilters = computed(() =>
  Boolean(
    filterProxyMode.value ||
      filterSeeded.value ||
      filterCacheHit.value ||
      filterAccount.value.trim() ||
      filterSourceAccount.value.trim(),
  ),
)

let reqSeq = 0
let activeAbort: AbortController | null = null

function abortInFlight() {
  if (activeAbort) {
    activeAbort.abort()
    activeAbort = null
  }
}

function isCanceledError(error: unknown): boolean {
  const err = error as any
  return Boolean(err?.code === 'ERR_CANCELED' || err?.name === 'AbortError' || err?.name === 'CanceledError')
}

function buildRecordQueryParams(): Record<string, unknown> {
  const params: Record<string, unknown> = {
    only_errors: false,
    page: playbackPage.value,
    page_size: playbackPageSize.value,
  }
  if (filterProxyMode.value) params.proxy_mode = filterProxyMode.value
  if (filterSeeded.value) params.seeded = filterSeeded.value
  if (filterCacheHit.value === 'hit') params.cache_hit = true
  else if (filterCacheHit.value === 'miss') params.cache_hit = false
  if (filterAccount.value.trim()) params.account = filterAccount.value.trim()
  if (filterSourceAccount.value.trim()) params.source_account = filterSourceAccount.value.trim()
  return params
}

async function loadAll() {
  abortInFlight()
  const seq = ++reqSeq
  const controller = new AbortController()
  activeAbort = controller
  loading.value = true
  try {
    const [recRes, statsRes, seedRes] = await Promise.all([
      http.get<{ total: number; page: number; page_size: number; items: PlaybackRecord[] }>('/playback/records', {
        params: buildRecordQueryParams(),
        signal: controller.signal,
      }),
      http.get<PlaybackStats>('/playback/stats', {
        params: { hours: playbackWindowHours.value, top_n: 10 },
        signal: controller.signal,
      }),
      http
        .get<PlaybackSeedingDashboard>('/playback/seeding-dashboard', {
          params: { hours: playbackWindowHours.value },
          signal: controller.signal,
        })
        .catch(() => null),
    ])
    if (seq !== reqSeq || controller.signal.aborted) return
    playbackRecords.value = recRes.data.items
    expandedDiagIds.value = {}
    playbackTotal.value = recRes.data.total
    playbackStats.value = statsRes.data
    seedingDashboard.value = seedRes?.data ?? null
  } catch (error) {
    if (seq !== reqSeq || controller.signal.aborted || isCanceledError(error)) return
    toast.error(extractErrorMessage(error, '加载播放遥测失败'))
  } finally {
    if (activeAbort === controller) activeAbort = null
    if (seq === reqSeq) loading.value = false
  }
}

async function loadRecordsOnly() {
  abortInFlight()
  const seq = ++reqSeq
  const controller = new AbortController()
  activeAbort = controller
  loading.value = true
  try {
    const recRes = await http.get<{ total: number; page: number; page_size: number; items: PlaybackRecord[] }>('/playback/records', {
      params: buildRecordQueryParams(),
      signal: controller.signal,
    })
    if (seq !== reqSeq || controller.signal.aborted) return
    playbackRecords.value = recRes.data.items
    expandedDiagIds.value = {}
    playbackTotal.value = recRes.data.total
  } catch (error) {
    if (seq !== reqSeq || controller.signal.aborted || isCanceledError(error)) return
    toast.error(extractErrorMessage(error, '加载播放记录失败'))
  } finally {
    if (activeAbort === controller) activeAbort = null
    if (seq === reqSeq) loading.value = false
  }
}

function formatMsCompact(ms: number | undefined): string {
  const val = Math.max(0, Math.round(Number(ms || 0)))
  if (val >= 1000) return `${(val / 1000).toFixed(2)}s`
  return `${val}ms`
}

function formatPlaybackLatency(r: PlaybackRecord): string {
  const mode = String(r.proxy_mode || '').toLowerCase()
  const totalMs = Math.max(0, Number(r.total_ms || 0))
  if (mode.includes('proxy')) {
    const rawStream = Number(r.stream_ms ?? 0)
    const rawTtfb =
      typeof r.ttfb_ms === 'number' && Number.isFinite(r.ttfb_ms)
        ? Math.max(0, Math.round(r.ttfb_ms))
        : rawStream > 0
          ? Math.max(0, totalMs - Math.round(rawStream))
          : Math.max(0, Number(r.resolve_ms || 0) + Number(r.link_ms || 0))
    const streamMs = rawStream > 0 ? rawStream : Math.max(0, totalMs - rawTtfb)
    return `首包 ${rawTtfb} ms · 传流 ${(streamMs / 1000).toFixed(1)}s`
  }
  return formatMsCompact(totalMs || r.resolve_ms || r.link_ms)
}

function formatStageBreakdown(r: PlaybackRecord): string {
  const a = Math.max(0, Math.round(Number(r.auth_ms || 0)))
  const rl = Math.max(0, Math.round(Number(r.rate_limit_ms || 0)))
  const res = Math.max(0, Math.round(Number(r.resolve_ms || r.link_ms || 0)))
  const out = Math.max(0, Math.round(Number(r.output_ms || 0)))
  const fmt = (v: number) => (v >= 1000 ? `${(v / 1000).toFixed(2)}s` : v > 0 ? `${v}ms` : '0')
  return `${fmt(a)} / ${fmt(rl)} / ${fmt(res)} / ${fmt(out)}`
}

function isNormalClientAbort(r: PlaybackRecord): boolean {
  const status = Number(r.status_code || 0)
  const reason = String(r.resolve_reason || '').trim().toLowerCase()
  return (reason === 'client_aborted' || status === 499) && (status < 400 || status === 499)
}

function changePlaybackWindow(hours: number) {
  playbackWindowHours.value = hours
  playbackPage.value = 1
  void loadAll()
}

function applyRecordFilters() {
  playbackPage.value = 1
  void loadRecordsOnly()
}

function resetRecordFilters() {
  filterProxyMode.value = ''
  filterSeeded.value = ''
  filterCacheHit.value = ''
  filterAccount.value = ''
  filterSourceAccount.value = ''
  playbackPage.value = 1
  void loadRecordsOnly()
}

function drillDownSeedingRank(name: string) {
  filterSeeded.value = 'only'
  if (seedingRankView.value === 'source') {
    filterSourceAccount.value = name
    filterAccount.value = ''
  } else {
    filterAccount.value = name
    filterSourceAccount.value = ''
  }
  playbackPage.value = 1
  void loadRecordsOnly()
}

function goPlaybackPage(nextPage: number) {
  const maxPage = Math.max(1, Math.ceil(playbackTotal.value / playbackPageSize.value))
  playbackPage.value = Math.max(1, Math.min(maxPage, nextPage))
  void loadRecordsOnly()
}

async function handlePurgePlaybackRecords() {
  const ok = await confirmDialog({
    title: '确认清理 30 天前的播放遥测记录？',
    description: '将删除超过 30 天的历史 302 播放遥测记录，不影响近 30 天统计。',
    confirmText: '确认清理',
    variant: 'destructive',
  })
  if (!ok) return
  try {
    const res = await purgePlaybackRecords(30)
    toast.success(`已清理 ${res.deleted} 条历史播放记录`)
    playbackPage.value = 1
    await loadAll()
  } catch (error) {
    toast.error(extractErrorMessage(error, '清理失败'))
  }
}

onMounted(loadAll)

onBeforeUnmount(() => {
  reqSeq += 1
  abortInFlight()
})
</script>

<template>
  <div class="space-y-4">
    <p class="text-xs text-[hsl(var(--muted-foreground))]">
      汇总指定时间窗内通过本站 302 直链/反代播放的总次数、播种分流大盘、趋势与热门影片；数据由 Go 播放引擎实时自动记录，详细首包起播耗时请切至「播放质量」。
    </p>
    <!-- 工具条：时间窗口 + 清理 / 刷新 -->
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="inline-flex rounded-full border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--card)/0.7)] p-0.5 text-xs">
        <button
          v-for="opt in WINDOW_OPTIONS"
          :key="opt.h"
          type="button"
          class="rounded-full px-2.5 py-1 transition-all cursor-pointer"
          :class="playbackWindowHours === opt.h ? 'mp-gradient-btn text-[hsl(var(--primary-foreground))] font-semibold' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
          @click="changePlaybackWindow(opt.h)"
        >
          {{ opt.t }}
        </button>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <Button v-if="canWrite" variant="outline" size="sm" :disabled="loading" @click="handlePurgePlaybackRecords">
          清理 30 天前
        </Button>
        <Button variant="outline" size="sm" :disabled="loading" @click="loadAll">
          <RefreshCw class="mr-1.5 h-4 w-4" :class="loading ? 'animate-spin' : ''" />
          刷新
        </Button>
      </div>
    </div>

    <div v-if="loading && !playbackStats" class="grid grid-cols-2 gap-2 sm:grid-cols-5">
      <Skeleton v-for="i in 5" :key="i" class="h-16 rounded-lg" />
    </div>
    <div v-else-if="playbackStats" class="grid grid-cols-2 gap-2 sm:grid-cols-5">
      <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3 py-2">
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">窗口播放次数</div>
        <div class="mt-0.5 text-base font-semibold">{{ playbackStats.total }}</div>
      </div>
      <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3 py-2">
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">缓存命中率</div>
        <div class="mt-0.5 text-base font-semibold">{{ Math.round((playbackStats.cache_hit_rate || 0) * 100) }}%</div>
      </div>
      <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3 py-2">
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">错误数</div>
        <div class="mt-0.5 text-base font-semibold text-rose-600">{{ playbackStats.errors }}</div>
      </div>
      <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3 py-2">
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">平均解析耗时</div>
        <div class="mt-0.5 text-base font-semibold">{{ playbackStats.avg_ms?.resolve ?? 0 }} ms</div>
      </div>
      <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3 py-2">
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">平均总耗时</div>
        <div class="mt-0.5 text-base font-semibold">{{ playbackStats.avg_ms?.total ?? 0 }} ms</div>
      </div>
    </div>

    <!-- 播种大盘 + 严格 302 实时绑定水位 -->
    <div
      v-if="seedingDashboard"
      data-testid="seeding-dashboard-card"
      class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 space-y-3.5"
    >
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex flex-wrap items-center gap-2">
          <div class="flex items-center gap-1.5 text-sm font-semibold">
            <Sprout class="h-4 w-4 text-amber-500" />
            <span>播种大盘 · 近 {{ currentWindowLabel }}</span>
          </div>
          <a
            href="/drives/routing"
            class="rounded-full bg-[hsl(var(--muted)/0.7)] px-2.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--primary))] hover:underline"
          >
            前往分流与风控，设置缓存自动清理 →
          </a>
        </div>
        <div class="inline-flex rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] p-0.5 text-[11px]">
          <button
            type="button"
            class="rounded-full px-2.5 py-0.5 transition cursor-pointer"
            :class="seedingRankView === 'target' ? 'bg-[hsl(var(--card))] font-semibold text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))]'"
            @click="seedingRankView = 'target'"
          >
            被播种账号
          </button>
          <button
            type="button"
            class="rounded-full px-2.5 py-0.5 transition cursor-pointer"
            :class="seedingRankView === 'source' ? 'bg-[hsl(var(--card))] font-semibold text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))]'"
            @click="seedingRankView = 'source'"
          >
            来源账号
          </button>
        </div>
      </div>

      <div class="grid grid-cols-2 gap-2 sm:grid-cols-4">
        <div class="rounded-lg border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.2)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">播种总次数</div>
          <div class="mt-0.5 text-lg font-semibold">{{ seedingDashboard.summary.total }}<span class="ml-0.5 text-xs font-normal text-[hsl(var(--muted-foreground))]">次</span></div>
        </div>
        <div class="rounded-lg border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.2)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">播种成功</div>
          <div class="mt-0.5 text-lg font-semibold text-emerald-600 dark:text-emerald-400">{{ seedingDashboard.summary.success }}</div>
        </div>
        <div class="rounded-lg border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.2)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">播种失败</div>
          <div class="mt-0.5 text-lg font-semibold text-rose-600 dark:text-rose-400">{{ seedingDashboard.summary.failed }}</div>
        </div>
        <div class="rounded-lg border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.2)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">被播种账号</div>
          <div class="mt-0.5 text-lg font-semibold">{{ seedingDashboard.summary.seeded_accounts_count }}<span class="ml-0.5 text-xs font-normal text-[hsl(var(--muted-foreground))]">个</span></div>
        </div>
      </div>

      <!-- 严格 302 模式实时绑定水位条 -->
      <div class="rounded-lg border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.18)] px-3 py-2 space-y-1.5">
        <div class="flex flex-wrap items-center justify-between gap-2 text-[11px]">
          <span class="inline-flex items-center gap-1.5 font-medium text-[hsl(var(--foreground))]">
            <Shield class="h-3.5 w-3.5 text-amber-500" />
            <span>严格 302 模式 · 各账号当前绑定用户</span>
          </span>
          <span class="text-[hsl(var(--muted-foreground))]">
            已绑定 {{ seedingDashboard.bound_accounts_count }} 个账号 · {{ seedingDashboard.total_active_ips }} 个活跃 IP
          </span>
        </div>
        <div v-if="seedingDashboard.active_leases.length" class="flex flex-wrap gap-1.5">
          <span
            v-for="lease in seedingDashboard.active_leases"
            :key="lease.account_id"
            class="inline-flex items-center gap-1.5 rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-2.5 py-0.5 text-[11px]"
          >
            <span class="rounded bg-[hsl(var(--primary)/0.14)] px-1.5 py-0.2 font-mono text-[10px] font-medium text-[hsl(var(--primary))]">
              {{ driveTypeLabel(lease.drive_type) }}
            </span>
            <span class="font-medium text-[hsl(var(--foreground))]">{{ lease.account_name }}</span>
            <span class="font-mono text-[hsl(var(--muted-foreground))]">
              {{ lease.active_ips }}/{{ lease.max_ips > 0 ? lease.max_ips : '∞' }}
            </span>
          </span>
        </div>
        <div v-else class="text-[11px] text-[hsl(var(--muted-foreground))]">
          暂无出口 IP 占用记录。设置账号或全局 IP 上限后，可在播放期间查看各账号的占用情况。
        </div>
      </div>

      <!-- 播种写频控实时状态条（仅在有活跃播种写消耗或触发拒写时显示） -->
      <div
        v-if="writeBudgetEntries.length"
        data-testid="seeding-write-budget-strip"
        class="rounded-lg border px-3 py-2 space-y-1.5"
        :class="
          writeBudgetHasRejections
            ? 'border-amber-500/45 bg-amber-500/10'
            : 'border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.14)]'
        "
      >
        <div class="flex flex-wrap items-center justify-between gap-2 text-[11px]">
          <span class="font-medium text-[hsl(var(--foreground))]">
            播种写频控实时消耗
            <span v-if="writeBudgetHasRejections" class="ml-1.5 rounded bg-amber-500/20 px-1.5 py-0.5 text-[10px] font-semibold text-amber-800 dark:text-amber-200">
              存在写限流拦截
            </span>
          </span>
          <span class="text-[hsl(var(--muted-foreground))]">
            单号上限 {{ seedingDashboard.write_budget_snapshot?.max_per_minute ?? 30 }}/分 · {{ seedingDashboard.write_budget_snapshot?.max_per_hour ?? 240 }}/时
          </span>
        </div>
        <div class="flex flex-wrap gap-1.5">
          <span
            v-for="wb in writeBudgetEntries"
            :key="wb.key"
            class="inline-flex items-center gap-1.5 rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-2.5 py-0.5 text-[11px]"
          >
            <span class="font-medium text-[hsl(var(--foreground))]">{{ wb.name }}</span>
            <span class="font-mono text-[hsl(var(--muted-foreground))]">
              近1分 {{ wb.min }} · 近1时 {{ wb.hour }} · 新建 {{ wb.created }}
            </span>
            <span v-if="wb.rejected > 0" class="font-mono font-semibold text-rose-600 dark:text-rose-400">
              拦截 {{ wb.rejected }}
            </span>
          </span>
        </div>
      </div>

      <!-- 播种占比排行（点击任意行一键下钻到下方明细） -->
      <div v-if="activeSeedingRanks.length" class="space-y-2">
        <button
          v-for="row in activeSeedingRanks"
          :key="row.key"
          type="button"
          class="block w-full rounded-lg border border-transparent px-2.5 py-2 text-left transition hover:border-[hsl(var(--border))] hover:bg-[hsl(var(--muted)/0.3)] cursor-pointer"
          @click="drillDownSeedingRank(row.name)"
        >
          <div class="flex flex-wrap items-center justify-between gap-2 text-xs">
            <div class="flex items-center gap-2 min-w-0">
              <span class="rounded bg-[hsl(var(--primary)/0.14)] px-1.5 py-0.5 font-mono text-[10px] font-semibold text-[hsl(var(--primary))]">
                {{ driveTypeLabel(row.drive) }}
              </span>
              <span class="truncate font-semibold text-[hsl(var(--foreground))]">{{ row.name }}</span>
            </div>
            <span class="text-[11px] text-[hsl(var(--muted-foreground))]">最近 {{ formatTime(row.last_at) }}</span>
          </div>
          <div class="mt-1.5 flex items-center gap-3">
            <div class="h-1.5 flex-1 overflow-hidden rounded-full bg-[hsl(var(--muted)/0.7)]">
              <div
                class="h-full rounded-full bg-[hsl(var(--primary))]"
                :style="{ width: `${Math.max(4, Math.round((row.total / maxSeedingRankTotal) * 100))}%` }"
              />
            </div>
            <div class="shrink-0 font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
              占比 {{ (row.ratio * 100).toFixed(1) }}% ·
              <b class="text-[hsl(var(--foreground))]">{{ row.total }} 次</b> ·
              <span class="text-emerald-600 dark:text-emerald-400">成功 {{ row.success }}</span> ·
              <span :class="row.failed > 0 ? 'text-rose-600 dark:text-rose-400' : ''">失败 {{ row.failed }}</span>
            </div>
          </div>
        </button>
      </div>
      <div v-else class="py-4 text-center text-xs text-[hsl(var(--muted-foreground))]">
        当前窗口内暂无子号播种或跨盘卸载记录（配置主/子号分流或开启高风控盘跨盘卸载后将自动统计）
      </div>
    </div>

    <!-- 播放趋势 + 热点排行榜 -->
    <div v-if="playbackStats" class="grid gap-4 lg:grid-cols-5">
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 lg:col-span-3">
        <div class="mb-3 flex items-center justify-between">
          <div class="flex items-center gap-1.5 text-sm font-semibold">
            <BarChart3 class="h-4 w-4 text-[hsl(var(--primary))]" />
            <span>播放趋势（按{{ playbackStats.trend_granularity === 'day' ? '天' : '小时' }}）</span>
          </div>
          <div class="flex items-center gap-3 text-[11px] text-[hsl(var(--muted-foreground))]">
            <span class="inline-flex items-center gap-1"><i class="h-2 w-2 rounded-xs bg-emerald-500" />命中</span>
            <span class="inline-flex items-center gap-1"><i class="h-2 w-2 rounded-xs bg-sky-500/70" />回源</span>
            <span class="inline-flex items-center gap-1"><i class="h-2 w-2 rounded-xs bg-rose-500" />异常</span>
          </div>
        </div>
        <div v-if="!trendPoints.length" class="py-10 text-center text-xs text-[hsl(var(--muted-foreground))]">暂无趋势数据</div>
        <div v-else class="space-y-2">
          <div class="flex h-36 items-end gap-1 overflow-x-auto pb-1">
            <div
              v-for="pt in trendPoints"
              :key="pt.bucket"
              class="group relative flex h-full min-w-[10px] flex-1 flex-col justify-end"
              :title="`${pt.bucket} · 总计 ${pt.total} 次（命中 ${pt.cache_hits} / 异常 ${pt.errors} / 均耗时 ${pt.avg_total_ms}ms）`"
            >
              <div
                class="flex w-full flex-col justify-end overflow-hidden rounded-t-xs bg-[hsl(var(--muted))]/40 transition-all group-hover:opacity-90"
                :style="{ height: `${Math.max(pt.total ? 8 : 2, Math.round((pt.total / trendMax) * 100))}%` }"
              >
                <div
                  v-if="pt.errors"
                  class="w-full bg-rose-500"
                  :style="{ height: `${Math.round((pt.errors / Math.max(1, pt.total)) * 100)}%` }"
                />
                <div
                  v-if="pt.total - pt.cache_hits - pt.errors > 0"
                  class="w-full bg-sky-500/75"
                  :style="{ height: `${Math.round(((pt.total - pt.cache_hits - pt.errors) / Math.max(1, pt.total)) * 100)}%` }"
                />
                <div
                  v-if="pt.cache_hits"
                  class="w-full bg-emerald-500"
                  :style="{ height: `${Math.round((pt.cache_hits / Math.max(1, pt.total)) * 100)}%` }"
                />
              </div>
            </div>
          </div>
          <div class="flex justify-between text-[10px] text-[hsl(var(--muted-foreground))]">
            <span>{{ trendPoints[0]?.bucket }}</span>
            <span>{{ trendPoints[Math.floor(trendPoints.length / 2)]?.bucket }}</span>
            <span>{{ trendPoints[trendPoints.length - 1]?.bucket }}</span>
          </div>
          <div v-if="driveEntries.length || clientEntries.length" class="flex flex-wrap gap-1.5 border-t border-[hsl(var(--border))] pt-2 text-[11px]">
            <span v-for="[k, v] in driveEntries" :key="`d-${k}`" class="rounded bg-[hsl(var(--muted))]/70 px-2 py-0.5">
              网盘 {{ driveTypeLabel(k) }}： <b>{{ v }}</b>
            </span>
            <span v-for="[k, v] in clientEntries" :key="`c-${k}`" class="rounded bg-[hsl(var(--primary))]/10 px-2 py-0.5 text-[hsl(var(--primary))]">
              端 {{ k }}: <b>{{ v }}</b>
            </span>
          </div>
        </div>
      </div>

      <!-- 热点影片 Top 10 -->
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 lg:col-span-2">
        <div class="mb-3 flex items-center gap-1.5 text-sm font-semibold">
          <Flame class="h-4 w-4 text-amber-500" />
          <span>热点影片 Top {{ hotItems.length || 10 }}</span>
        </div>
        <div v-if="!hotItems.length" class="py-10 text-center text-xs text-[hsl(var(--muted-foreground))]">窗口内暂无热点播放影片</div>
        <div v-else class="space-y-2">
          <div v-for="(item, idx) in hotItems" :key="item.title" class="space-y-1 text-xs">
            <div class="flex items-center justify-between gap-2">
              <div class="flex min-w-0 items-center gap-1.5">
                <span
                  class="inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-full text-[10px] font-bold"
                  :class="idx < 3 ? 'bg-amber-500/20 text-amber-600' : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'"
                >
                  {{ idx + 1 }}
                </span>
                <span class="truncate font-medium" :title="item.file_path || item.title">{{ item.title }}</span>
              </div>
              <span class="shrink-0 font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
                <b>{{ item.plays }}</b> 次 · {{ item.avg_ms }}ms
              </span>
            </div>
            <div class="h-1.5 w-full overflow-hidden rounded-full bg-[hsl(var(--muted))]/60">
              <div
                class="h-full rounded-full bg-[hsl(var(--primary))]"
                :style="{ width: `${Math.max(6, Math.round((item.plays / hotMaxPlays) * 100))}%` }"
              />
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- 播放记录明细（多维筛选 + 播种徽标 + 四阶段耗时） -->
    <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] overflow-hidden">
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.2)] px-3 py-2.5 text-xs">
        <div class="flex flex-wrap items-center gap-2">
          <select
            v-model="filterProxyMode"
            class="h-8 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs"
            @change="applyRecordFilters"
          >
            <option value="">全部模式</option>
            <option value="302">仅 302 直链</option>
            <option value="proxy">仅服务端反代</option>
          </select>
          <select
            v-model="filterSeeded"
            class="h-8 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs"
            @change="applyRecordFilters"
          >
            <option value="">播种不限</option>
            <option value="only">仅播种 / 跨盘卸载</option>
            <option value="non_seeded">非播种（主号直播）</option>
          </select>
          <select
            v-model="filterCacheHit"
            class="h-8 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs"
            @change="applyRecordFilters"
          >
            <option value="">缓存不限</option>
            <option value="hit">仅缓存命中</option>
            <option value="miss">仅回源解析</option>
          </select>
          <input
            v-model="filterAccount"
            type="text"
            placeholder="账号名..."
            class="h-8 w-28 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs"
            @keyup.enter="applyRecordFilters"
          />
          <input
            v-model="filterSourceAccount"
            type="text"
            placeholder="来源账号/盘..."
            class="h-8 w-28 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs"
            @keyup.enter="applyRecordFilters"
          />
          <Button variant="outline" size="sm" :disabled="loading" @click="applyRecordFilters">应用</Button>
          <Button v-if="hasActiveRecordFilters" variant="ghost" size="sm" :disabled="loading" @click="resetRecordFilters">重置</Button>
        </div>
        <span class="text-[11px] text-[hsl(var(--muted-foreground))]">共 {{ playbackTotal }} 条</span>
      </div>

      <div v-if="loading && !playbackRecords.length" class="space-y-2 p-4">
        <Skeleton class="h-6 w-full" />
        <Skeleton class="h-6 w-full" />
        <Skeleton class="h-6 w-3/4" />
      </div>
      <div v-else-if="!playbackRecords.length" class="py-12 text-center text-xs text-[hsl(var(--muted-foreground))]">暂无 302 播放记录</div>
      <div v-else class="w-full overflow-x-auto">
        <table class="mp-table w-full min-w-[640px] lg:min-w-[820px] text-xs">
          <thead class="bg-[hsl(var(--muted))]/60 text-left text-[hsl(var(--muted-foreground))]">
            <tr>
              <th class="px-3 py-2">路径 / 影片</th>
              <th class="px-3 py-2">代理模式</th>
              <th class="px-3 py-2">账号 / 驱动</th>
              <th class="px-3 py-2">播种</th>
              <th class="px-3 py-2">起播 / 传流耗时</th>
              <th class="px-3 py-2">阶段(鉴/限/解/出)</th>
              <th class="px-3 py-2">状态</th>
              <th class="px-3 py-2">时间</th>
            </tr>
          </thead>
          <tbody>
            <template v-for="{ record: r, diagnosis } in decoratedRecords" :key="r.id">
              <tr class="border-t border-[hsl(var(--border))]">
                <td class="max-w-[260px] px-3 py-2">
                  <div class="truncate font-medium text-[hsl(var(--foreground))]" :title="r.media_title || r.file_path || r.route">
                    {{ r.media_title || r.file_path || r.route }}
                  </div>
                  <div v-if="r.file_path || r.route" class="truncate font-mono text-[10px] text-[hsl(var(--muted-foreground))]" :title="r.file_path || r.route">
                    {{ r.file_path || r.route }}
                  </div>
                </td>
                <td class="px-3 py-2 whitespace-nowrap">
                  <span class="rounded-full bg-[hsl(var(--primary)/0.14)] px-2 py-0.5 text-[11px] font-medium text-[hsl(var(--primary))]">
                    {{ proxyModeLabel(r.proxy_mode) }}
                  </span>
                </td>
                <td class="px-3 py-2 whitespace-nowrap">
                  <div class="font-medium text-[hsl(var(--foreground))]">{{ r.seed_source_account || '—' }}</div>
                  <div class="font-mono text-[10px] text-[hsl(var(--muted-foreground))]">{{ r.seed_source_drive ? driveTypeLabel(r.seed_source_drive) : '—' }}</div>
                </td>
                <td class="px-3 py-2 whitespace-nowrap">
                  <span
                    v-if="r.is_seeded"
                    class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[10px] font-semibold text-amber-700 dark:text-amber-300"
                    :title="r.seed_source_label ? `来源：${r.seed_source_label}` : '播种 / 跨盘分流'"
                  >
                    播种
                  </span>
                  <span v-else class="text-[hsl(var(--muted-foreground))]">—</span>
                </td>
                <td class="px-3 py-2 font-mono text-[11px] whitespace-nowrap">{{ formatPlaybackLatency(r) }}</td>
                <td class="px-3 py-2 font-mono text-[11px] text-[hsl(var(--muted-foreground))] whitespace-nowrap">{{ formatStageBreakdown(r) }}</td>
                <td class="px-3 py-2 whitespace-nowrap">
                  <div class="inline-flex items-center gap-1.5">
                    <span
                      v-if="r.error_stage && !isNormalClientAbort(r)"
                      class="rounded-full bg-rose-500/15 px-2 py-0.5 text-[10px] font-medium text-rose-600 dark:text-rose-400"
                      :title="`${playbackMessage(r.error_stage)}：${playbackMessage(r.error_reason)}`"
                    >
                      {{ r.status_code || playbackMessage(r.error_stage) }}
                    </span>
                    <span
                      v-else
                      class="rounded-full px-2 py-0.5 text-[10px] font-medium"
                      :class="r.cache_hit ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300' : 'bg-sky-500/15 text-sky-700 dark:text-sky-300'"
                    >
                      {{ r.cache_hit ? `${r.status_code}·缓存` : `${r.status_code}` }}
                    </span>
                    <button
                      v-if="diagnosis"
                      type="button"
                      data-testid="playback-diag-toggle"
                      class="inline-flex items-center gap-0.5 rounded-full border px-2 py-0.5 text-[10px] font-medium transition hover:opacity-85 cursor-pointer"
                      :class="diagPillClass(diagnosis.tone)"
                      :aria-expanded="isDiagExpanded(r.id)"
                      @click="toggleDiag(r.id)"
                    >
                      <span>看原因</span>
                      <ChevronUp v-if="isDiagExpanded(r.id)" class="h-3 w-3" />
                      <ChevronDown v-else class="h-3 w-3" />
                    </button>
                  </div>
                </td>
                <td class="px-3 py-2 whitespace-nowrap text-[hsl(var(--muted-foreground))]">{{ formatTime(r.created_at) }}</td>
              </tr>
              <tr v-if="diagnosis && isDiagExpanded(r.id)" data-testid="playback-diag-row">
                <td colspan="8" class="px-3 pb-3 pt-0.5">
                  <div
                    data-testid="playback-diag-panel"
                    class="flex flex-col gap-2 rounded-lg border px-3 py-2.5 text-xs whitespace-normal break-words sm:flex-row sm:items-center sm:justify-between"
                    :class="diagPanelClass(diagnosis.tone)"
                  >
                    <div class="min-w-0 flex-1 space-y-1">
                      <div class="flex flex-wrap items-center gap-1.5">
                        <span
                          class="inline-flex items-center rounded-full border px-2 py-0.5 text-[10px] font-semibold"
                          :class="diagPillClass(diagnosis.tone)"
                        >
                          {{ diagnosis.badge }}
                        </span>
                        <span class="font-medium text-[hsl(var(--foreground))]">{{ diagnosis.summary }}</span>
                      </div>
                      <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                        建议：{{ diagnosis.suggestion }}
                      </p>
                    </div>
                    <a
                      v-if="diagnosis.actionTo && diagnosis.actionLabel"
                      :href="diagnosis.actionTo"
                      data-testid="playback-diag-action"
                      class="inline-flex shrink-0 items-center gap-1 self-start rounded-lg border border-[hsl(var(--primary)/0.35)] bg-[hsl(var(--card))] px-2.5 py-1 text-[11px] font-medium text-[hsl(var(--primary))] transition hover:bg-[hsl(var(--primary)/0.1)] sm:self-center"
                    >
                      <span>{{ diagnosis.actionLabel }}</span>
                      <ArrowUpRight class="h-3.5 w-3.5" />
                    </a>
                  </div>
                </td>
              </tr>
            </template>
          </tbody>
        </table>
      </div>

      <div
        v-if="playbackTotal > playbackPageSize"
        class="flex items-center justify-between border-t border-[hsl(var(--border))] px-3 py-2 text-xs text-[hsl(var(--muted-foreground))]"
      >
        <span>共 {{ playbackTotal }} 条 · 第 {{ playbackPage }} / {{ Math.max(1, Math.ceil(playbackTotal / playbackPageSize)) }} 页</span>
        <div class="flex items-center gap-2">
          <Button variant="outline" size="sm" :disabled="playbackPage <= 1 || loading" @click="goPlaybackPage(playbackPage - 1)">上一页</Button>
          <Button variant="outline" size="sm" :disabled="playbackPage * playbackPageSize >= playbackTotal || loading" @click="goPlaybackPage(playbackPage + 1)">下一页</Button>
        </div>
      </div>
    </div>
  </div>
</template>
