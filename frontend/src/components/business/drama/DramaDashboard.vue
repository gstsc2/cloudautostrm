<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import {
  Zap,
  HardDrive,
  RefreshCw,
  ArrowRight,
  ArrowUpRight,
  AlertTriangle,
} from 'lucide-vue-next'
import DriveIcon from '@/components/business/drive/DriveIcon.vue'
import ManualOrganizeDrawer, { type ManualOrganizeContext } from '@/components/business/organize/ManualOrganizeDrawer.vue'
import { fetchOrganizeRecords } from '@/api/organizeHub'
import type { OrganizeRecordItem } from '@/types/organizeHub'
import { useHomeDashboardData } from '@/composables/useHomeDashboardData'
import { useToast } from '@/composables/useToast'
import { formatBytes, formatPercent } from '@/lib/capacity'
import { parseServerDate } from '@/lib/datetime'
import { STAGE_LABELS } from '@/lib/operationLogLabels'
import type { HomeWidgetSize } from '@/composables/useHomeLayout'

const props = withDefaults(
  defineProps<{
    section?: 'activity' | 'storage' | 'both'
    size?: HomeWidgetSize
  }>(),
  {
    section: 'both',
    size: 'M',
  },
)

const router = useRouter()
const { toast } = useToast()
const dash = useHomeDashboardData()

const recentOrganizeItems = ref<OrganizeRecordItem[]>([])
const todaySuccess = ref(0)
const quickOrganizeOpen = ref(false)
const quickOrganizeCtx = ref<ManualOrganizeContext | null>(null)

async function loadRecentOrganize() {
  try {
    const res = await fetchOrganizeRecords({ page: 1, page_size: 16, group_by: 'item' })
    recentOrganizeItems.value = res.items || []
    todaySuccess.value = res.counts?.today_success ?? 0
  } catch {
    // 非阻断
  }
}

function openQuickOrganize(rec: OrganizeRecordItem) {
  quickOrganizeCtx.value = {
    storage_kind: rec.storage_kind,
    storage_label: rec.storage_label,
    account_id: rec.account_id,
    account_name: rec.account_name,
    target_root: rec.target_dir,
    media_type: rec.media_type,
    title: rec.title,
    year: rec.year,
    season: rec.season,
    episode: rec.episode,
    tmdb_id: rec.tmdb_id,
    category: rec.category,
    plan_item_id: rec.source_kind === 'monitor' ? rec.raw_id : null,
    items: [
      {
        path: rec.target_path || rec.origin_path,
        origin_path: rec.origin_path || rec.target_path,
        name: rec.target_name || rec.origin_name,
        origin_name: rec.origin_name,
        fid: rec.fid,
        record_id: rec.record_id,
      },
    ],
  }
  quickOrganizeOpen.value = true
}

onMounted(() => {
  dash.ensureLoaded()
  if (props.section === 'activity' || props.section === 'both') {
    void loadRecentOrganize()
  }
})

const activityTabs = [
  { key: 'all', label: '全部' },
  { key: 'success', label: '成功' },
  { key: 'error', label: '异常' },
] as const
const actFilter = ref<(typeof activityTabs)[number]['key']>('all')

const stageLabels: Record<string, string> = {
  ...STAGE_LABELS,
  start: '开始执行',
  validate_schedule: '检查执行时间',
  select_account: '选择网盘账号',
  validate_account: '检查网盘账号',
  dynamic_search_gate: '动态搜源检查',
  auto_search_backfill: '自动搜源补齐',
  share_parse: '解析分享链接',
  get_stoken: '验证分享链接',
  fetch_share_items: '读取分享文件',
  shareurl_ban: '检查失效链接',
  shareurl_autoupdate_after: '更新分享链接',
  execute_drama: '追剧转存',
  execute_generic: '执行转存',
  ensure_dest_dir: '检查目标目录',
  plan_transfer: '规划转存',
  save_file: '转存文件',
  move_files: '移动文件',
  rename: '重命名文件',
  subdir_sync: '同步子目录',
  cross_drive_backup: '跨盘备份',
  auto_unarchive: '自动解压',
  scan: '扫描文件',
  rescan: '重新扫描',
  diff: '比对文件',
  copying: '复制文件',
  apply: '应用变更',
  refresh: '刷新目录',
  linked_sync_prepare: '准备联动同步',
  linked_pre_refresh_lsdir: '刷新联动目录',
  linked_strm_delta: '更新播放链接',
  linked_cas_delta: '更新加密播放文件',
  load_plugins: '加载插件',
  plugin_task_before: '执行任务前插件',
  plugin_run: '运行插件',
  plugin_task_after: '执行任务后插件',
  sync_plugin_task_before: '执行同步前插件',
  sync_plugin_run: '运行同步插件',
  sync_plugin_task_after: '执行同步后插件',
  sync_plugin_error: '同步插件异常',
  error: '执行异常',
  end: '执行结束',
}

function stageLabel(stage: string | null | undefined, fallback: string) {
  const raw = stage?.trim() || ''
  const code = raw.toLowerCase()
  if (Object.hasOwn(stageLabels, code)) return stageLabels[code]
  return /[\u4e00-\u9fff]/.test(raw) ? raw : fallback
}

function failurePreview(message: string) {
  return message.replace(/^\s*阶段\s*=\s*([\w.-]+)\s*[:：]\s*/i, (_, stage: string) =>
    `${stageLabel(stage, '执行异常')}：`,
  )
}

const ART_GRADIENTS = [
  'linear-gradient(155deg,#274f68,#101d28)',
  'linear-gradient(155deg,#642f3a,#241115)',
  'linear-gradient(155deg,#6b4e2b,#1d160f)',
  'linear-gradient(155deg,#2b5441,#102019)',
  'linear-gradient(155deg,#433a69,#171426)',
  'linear-gradient(155deg,#744427,#24140c)',
]

function relativeTimeText(iso?: string | null): string {
  if (!iso) return '刚刚'
  const d = parseServerDate(iso)
  if (!d) return String(iso).slice(0, 16)
  const diffSec = Math.max(0, Math.floor((Date.now() - d.getTime()) / 1000))
  if (diffSec < 60) return '刚刚'
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)}分钟前`
  if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}小时前`
  return `${Math.floor(diffSec / 86400)}天前`
}

const activityStyles = {
  success: { pill: 'bg-emerald-500/12 text-emerald-700 dark:text-emerald-400', dot: 'bg-emerald-500' },
  error: { pill: 'bg-rose-500/12 text-rose-600 dark:text-rose-400', dot: 'bg-rose-500' },
  skipped: { pill: 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]', dot: 'bg-slate-400' },
  other: { pill: 'bg-amber-500/12 text-amber-700 dark:text-amber-300', dot: 'bg-amber-500' },
}

type TimelineRow = {
  key: string
  kind: keyof typeof activityStyles
  title: string
  badge: string
  path: string
  statusText: string
  timeText: string
  posterUrl?: string
  gradient?: string
  timestamp: number
  record?: OrganizeRecordItem
}

function activityStatus(status: string, source: 'organize' | 'transfer'): Pick<TimelineRow, 'kind' | 'statusText'> {
  const organize = source === 'organize'
  switch (status.trim().toLowerCase()) {
    case 'success': return { kind: 'success', statusText: organize ? '已入库' : '自动转存完成' }
    case 'failed':
    case 'error': return { kind: 'error', statusText: organize ? '整理失败' : '执行失败' }
    case 'skipped': return { kind: 'skipped', statusText: organize ? '已跳过' : '无新增' }
    case 'needs_confirm': return { kind: 'other', statusText: '待确认' }
    case 'pending':
    case 'queued': return { kind: 'other', statusText: '等待执行' }
    case 'running': return { kind: 'other', statusText: '执行中' }
    case 'cancelled': return { kind: 'other', statusText: '已取消' }
    default: return { kind: 'other', statusText: '状态未知' }
  }
}

function episodeTag(season?: number | null, episode?: number | null) {
  return season != null && episode != null
    ? `S${String(season).padStart(2, '0')}E${String(episode).padStart(2, '0')}`
    : ''
}

const allActivityRows = computed<TimelineRow[]>(() => {
  const rows: TimelineRow[] = []
  const taskById = new Map(dash.dramaTasks.value.map((t) => [t.id, t]))

  for (const record of recentOrganizeItems.value) {
    rows.push({
      key: `organize-${record.record_id}`,
      ...activityStatus(record.status, 'organize'),
      record,
      title: record.title,
      badge: record.storage_label,
      path: record.target_path || record.origin_path || record.origin_name,
      timeText: relativeTimeText(record.created_at),
      timestamp: parseServerDate(record.created_at)?.getTime() ?? 0,
    })
  }

  const failureKeys = new Set<string>()
  for (const task of dash.dramaTasks.value) {
    for (const ex of task.executions || []) {
      const status = activityStatus(ex.status, 'transfer')
      const isFail = status.kind === 'error'
      const startedDt = parseServerDate(ex.started_at)
      const finishedDt = parseServerDate(ex.finished_at)
      const startedMs = startedDt ? startedDt.getTime() : 0
      const durText =
        startedDt && finishedDt
          ? `${Math.max(0.1, (finishedDt.getTime() - startedDt.getTime()) / 1000).toFixed(1)}s`
          : ''
      const prog = task.drama_update_progress
      if (isFail) failureKeys.add(`${task.id}:${startedMs}`)
      rows.push({
        key: `ex-${task.id}-${ex.id}`,
        ...status,
        title: task.taskname || `任务 #${task.id}`,
        badge: episodeTag(prog?.saved_season, prog?.saved_episode) || stageLabel(ex.stage, isFail ? '异常' : '转存'),
        path: isFail
          ? failurePreview(ex.message || task.savepath || '执行异常，请查看日志')
          : `${task.account_name ? `${task.account_name} · ` : ''}${task.savepath || '/'}`,
        timeText: durText ? `${relativeTimeText(ex.started_at)} · ${durText}` : relativeTimeText(ex.started_at),
        posterUrl: dash.posterUrlForTask(task),
        gradient: ART_GRADIENTS[task.id % ART_GRADIENTS.length],
        timestamp: startedMs,
      })
    }
  }

  // 概览可能重复列出同一次失败，以任务和开始时间匹配，优先保留执行详情。
  for (const f of dash.dramaOverview.value?.recent_failures || []) {
    const status = activityStatus(f.status, 'transfer')
    if (status.kind !== 'error') continue
    const ms = parseServerDate(f.started_at)?.getTime() ?? 0
    const key = `${f.task_id}:${ms}`
    if (failureKeys.has(key)) continue
    failureKeys.add(key)
    rows.push({
      key: `fail-${key}`,
      ...status,
      title: f.taskname || `任务 #${f.task_id}`,
      badge: stageLabel(f.stage, '异常'),
      path: failurePreview(f.message || '执行异常，点击查看运行日志'),
      timeText: relativeTimeText(f.started_at),
      posterUrl: dash.posterUrlForTask(taskById.get(f.task_id)),
      gradient: ART_GRADIENTS[(f.task_id || 1) % ART_GRADIENTS.length],
      timestamp: ms,
    })
  }

  rows.sort((a, b) => b.timestamp - a.timestamp)
  return rows
})

const activityGroups = computed(() => {
  const all = allActivityRows.value
  return {
    all,
    success: all.filter((row) => row.kind === 'success'),
    error: all.filter((row) => row.kind === 'error'),
    skipped: all.filter((row) => row.kind === 'skipped'),
  }
})

const pinnedOrganizeAlerts = computed(() => {
  if (actFilter.value !== 'all') return []
  return activityGroups.value.all
    .flatMap(({ record, kind }) => record && (kind === 'error' || record.status === 'needs_confirm') ? [record] : [])
    .slice(0, 2)
})

const visibleActivityRows = computed(() => {
  const limit = props.size === 'S' ? 3 : props.size === 'L' ? 8 : 5
  const pinned = new Set(pinnedOrganizeAlerts.value)
  return activityGroups.value[actFilter.value]
    .filter((row) => !row.record || !pinned.has(row.record))
    .slice(0, limit)
})

// ── Storage Distribution (macOS Segmented Bar + 2x2 Per-Drive Cards) ──
const DRIVE_SEGMENT_COLORS: Record<string, string> = {
  quark: '#c9963b',
  '115': '#0ea5e9',
  cloud189: '#10b981',
  aliyun: '#8b5cf6',
  baidu: '#3b82f6',
  uc: '#a855f7',
  '123pan': '#2563eb',
  xunlei: '#06b6d4',
  cloud139: '#14b8a6',
  guangya: '#22c55e',
}

function driveColor(driveType: string, idx: number): string {
  const hit = DRIVE_SEGMENT_COLORS[String(driveType || '').toLowerCase()]
  if (hit) return hit
  const palette = ['#c9963b', '#0ea5e9', '#10b981', '#8b5cf6', '#f59e0b']
  return palette[idx % palette.length]
}

const DRIVE_SHORT_LABELS: Record<string, string> = {
  quark: '夸克',
  '115': '115',
  cloud189: '天翼',
  aliyun: '阿里',
  baidu: '百度',
  uc: 'UC',
  '123pan': '123',
  xunlei: '迅雷',
  cloud139: '移动',
  guangya: '光鸭',
}

const storageSummary = computed(() => dash.capacityOverview.value?.summary || null)
const storageAccounts = computed(() => {
  const list = dash.capacityOverview.value?.accounts || []
  return list.map((acc, idx) => {
    const used = Number(acc.used_space || 0)
    const total = Number(acc.total_space || 0)
    const ratio = acc.usage_ratio != null ? Number(acc.usage_ratio) : total > 0 ? used / total : 0
    const warnThreshold = (Number(acc.capacity_warning_threshold || 85) || 85) / 100
    return {
      id: acc.id,
      name: acc.name,
      driveType: acc.drive_type,
      shortType: DRIVE_SHORT_LABELS[String(acc.drive_type || '').toLowerCase()] || acc.drive_type,
      used,
      total,
      ratio,
      pct: Math.min(100, Math.max(0, Math.round(ratio * 1000) / 10)),
      warning: total > 0 && ratio >= warnThreshold,
      color: driveColor(acc.drive_type, idx),
    }
  })
})

const remainingSpaceText = computed(() => {
  const used = Number(storageSummary.value?.total_used_space || 0)
  const total = Number(storageSummary.value?.total_space || 0)
  if (total <= 0) return '—'
  return formatBytes(Math.max(0, total - used))
})

const storageSegments = computed(() => {
  const totalCap = Number(storageSummary.value?.total_space || 0)
  if (totalCap <= 0) return []
  const usedList = storageAccounts.value
    .filter((a) => a.used > 0)
    .sort((a, b) => b.used - a.used)
  const MAX_SEG = 6
  const head = usedList.slice(0, MAX_SEG)
  const rest = usedList.slice(MAX_SEG)
  const segs = head.map((a) => ({
    id: String(a.id),
    name: a.name,
    usedText: formatBytes(a.used),
    widthPct: Math.max(1.2, Math.round((a.used / totalCap) * 1000) / 10),
    color: a.color,
  }))
  if (rest.length > 0) {
    const restUsed = rest.reduce((sum, x) => sum + x.used, 0)
    segs.push({
      id: 'others',
      name: `其他 ${rest.length} 个账号`,
      usedText: formatBytes(restUsed),
      widthPct: Math.max(1.2, Math.round((restUsed / totalCap) * 1000) / 10),
      color: '#94a3b8',
    })
  }
  const sumPct = segs.reduce((s, x) => s + x.widthPct, 0)
  if (sumPct > 100) {
    return segs.map((x) => ({ ...x, widthPct: Math.round((x.widthPct / sumPct) * 1000) / 10 }))
  }
  return segs
})

const visibleStorageAccounts = computed(() => {
  if (props.size === 'S') return []
  if (props.size === 'L') return storageAccounts.value
  return storageAccounts.value.slice(0, 4)
})

async function handleRefreshStorage() {
  try {
    await dash.refreshCapacity()
    toast.success('存储容量快照已刷新')
  } catch (e: any) {
    toast.error(e?.message || '刷新存储快照失败')
  }
}
</script>

<template>
  <!-- Activity Timeline Panel -->
  <div
    v-if="section === 'activity' || section === 'both'"
    class="satin-panel flex h-full flex-col justify-between rounded-[22px] border border-[var(--apple-hairline)] bg-[var(--apple-surface)] p-4 shadow-[var(--apple-shadow-card)]"
  >
    <div>
      <!-- Header -->
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--apple-hairline)] pb-2.5">
        <div class="flex items-center gap-2.5">
          <span class="flex h-7 w-7 items-center justify-center rounded-[9px] bg-[var(--apple-gold-soft)] text-[var(--apple-gold)]">
            <Zap class="h-3.5 w-3.5" />
          </span>
          <div>
            <div class="text-[15px] font-semibold tracking-[-0.02em] text-[hsl(var(--foreground))]">近期整理与入库</div>
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">
              追剧转存与监控整理合并流 · 今日入库 {{ todaySuccess }} 条
            </div>
          </div>
        </div>

        <div class="inline-flex items-center gap-0.5 rounded-full bg-[var(--apple-recessed)] p-[2.5px]">
          <button
            v-for="tab in activityTabs"
            :key="tab.key"
            type="button"
            class="rounded-full px-2.5 py-1 text-[11.5px] font-medium transition cursor-pointer"
            :aria-pressed="actFilter === tab.key"
            :class="actFilter === tab.key ? 'bg-[var(--apple-pill-active)] text-[hsl(var(--foreground))] font-semibold shadow-sm' : 'text-[hsl(var(--muted-foreground))]'"
            @click="actFilter = tab.key"
          >
            {{ tab.label }}
            <span class="ml-0.5 font-bold tabular-nums" :class="{ 'text-rose-500': tab.key === 'error' && activityGroups.error.length }">
              {{ activityGroups[tab.key].length }}
            </span>
          </button>
        </div>
      </div>

      <!-- v2.39.13: 失败 / 待确认自动置顶提醒（最多 2 条 + 一键去处理） -->
      <div v-if="pinnedOrganizeAlerts.length" class="mt-2.5 space-y-1.5">
        <div
          v-for="alert in pinnedOrganizeAlerts"
          :key="`pin-${alert.record_id}`"
          class="flex items-center justify-between gap-2 rounded-xl border px-3 py-2 text-xs"
          :class="
            alert.status === 'needs_confirm'
              ? 'border-rose-500/30 bg-rose-500/8 text-rose-700 dark:text-rose-300'
              : 'border-amber-500/35 bg-amber-500/10 text-amber-800 dark:text-amber-300'
          "
        >
          <div class="flex min-w-0 items-center gap-2">
            <AlertTriangle class="h-3.5 w-3.5 shrink-0" />
            <div class="min-w-0">
              <div class="truncate font-semibold">
                [{{ alert.status === 'needs_confirm' ? '待确认' : '失败' }}] {{ alert.title }}
              </div>
              <div class="truncate text-[11px] opacity-85">{{ alert.reason || alert.origin_name }}</div>
            </div>
          </div>
          <button
            type="button"
            class="shrink-0 rounded-full bg-[hsl(var(--card))] px-2.5 py-1 text-[11px] font-semibold text-[hsl(var(--foreground))] shadow-2xs hover:bg-[hsl(var(--accent))] cursor-pointer"
            @click="openQuickOrganize(alert)"
          >
            去处理
          </button>
        </div>
      </div>

      <div v-if="visibleActivityRows.length" class="relative my-2 flex flex-col gap-0.5">
        <div class="pointer-events-none absolute top-4 bottom-4 left-[10px] w-[1.5px] bg-[var(--apple-hairline)]" />
        <div
          v-for="row in visibleActivityRows"
          :key="row.key"
          class="relative flex items-center justify-between gap-2.5 rounded-[13px] py-1.5 pr-2 pl-6 transition hover:bg-[var(--apple-recessed)] cursor-pointer"
          @click="row.record ? openQuickOrganize(row.record) : router.push(row.kind === 'error' ? '/logs' : '/tasks')"
        >
          <span
            class="absolute top-1/2 left-[6.5px] h-2 w-2 -translate-y-1/2 rounded-full border border-[hsl(var(--card))]"
            :class="activityStyles[row.kind].dot"
          />
          <div class="flex min-w-0 flex-1 items-center gap-2.5">
            <div
              v-if="!row.record"
              class="flex h-[38px] w-[28px] shrink-0 items-center justify-center overflow-hidden rounded-[7px] text-[9px] font-bold text-white shadow-sm"
              :style="!row.posterUrl ? { background: row.gradient } : undefined"
            >
              <img v-if="row.posterUrl" :src="row.posterUrl" :alt="row.title" class="h-full w-full object-cover" loading="lazy" />
              <span v-else>{{ row.title.slice(0, 2) }}</span>
            </div>
            <div class="min-w-0 flex-1">
              <div class="flex items-center gap-1.5">
                <span class="truncate text-[13px] font-semibold text-[hsl(var(--foreground))]">{{ row.title }}</span>
                <span
                  v-if="row.record?.season != null && row.record.episode != null"
                  class="shrink-0 rounded-full bg-[var(--apple-recessed)] px-1.5 py-0.5 font-mono text-[10px] font-medium text-[hsl(var(--primary))]"
                >
                  {{ episodeTag(row.record.season, row.record.episode) }}
                </span>
                <span v-if="row.badge" class="shrink-0 rounded-full bg-[var(--apple-recessed)] px-1.5 py-0.5 text-[10px] font-medium text-[hsl(var(--muted-foreground))]">
                  {{ row.badge }}
                </span>
              </div>
              <div class="mt-0.5 truncate text-[11px] text-[hsl(var(--muted-foreground))]">{{ row.path }}</div>
            </div>
          </div>
          <div class="flex shrink-0 flex-col items-end gap-0.5 text-right">
            <span class="rounded-full px-2 py-0.5 text-[10.5px] font-semibold" :class="activityStyles[row.kind].pill">
              {{ row.statusText }}
            </span>
            <span class="text-[11px] tabular-nums text-[hsl(var(--muted-foreground)/0.75)]">{{ row.timeText }}</span>
          </div>
        </div>
      </div>

      <div v-else-if="!pinnedOrganizeAlerts.length && dash.dramaLoading.value" class="my-2 space-y-2">
        <div v-for="i in 3" :key="i" class="h-12 animate-pulse rounded-[13px] bg-[hsl(var(--muted)/0.65)]" />
      </div>

      <div v-else-if="!pinnedOrganizeAlerts.length" class="flex flex-col items-center justify-center gap-2 py-7 text-center text-xs text-[hsl(var(--muted-foreground))]">
        <span v-if="actFilter === 'error'">近期暂无异常记录</span>
        <span v-else-if="actFilter === 'success'">近期暂无成功记录</span>
        <span v-else>暂无转存与整理动态，创建追剧任务或配置目录监控后自动展示</span>
        <button
          v-if="actFilter === 'all'"
          type="button"
          class="rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3.5 py-1 text-[11.5px] font-medium text-[hsl(var(--foreground))] transition hover:bg-[hsl(var(--accent))] cursor-pointer"
          @click="router.push('/discover')"
        >
          去影视发现添加追剧
        </button>
      </div>
    </div>

    <!-- Footer Summary -->
    <div class="flex flex-wrap items-center justify-between gap-2 border-t border-[var(--apple-hairline)] pt-2.5 text-[11.5px] text-[hsl(var(--muted-foreground))]">
      <div class="flex items-center gap-3 tabular-nums">
        <span>成功 <strong class="text-emerald-600 dark:text-emerald-400">{{ activityGroups.success.length }}</strong></span>
        <span>跳过 <strong class="text-[hsl(var(--foreground))]">{{ activityGroups.skipped.length }}</strong></span>
        <span>异常 <strong class="text-rose-500">{{ activityGroups.error.length }}</strong></span>
      </div>
      <div class="flex items-center gap-3">
        <button type="button" class="inline-flex items-center gap-0.5 text-[12px] font-medium text-[var(--apple-gold)] hover:opacity-80 cursor-pointer" @click="router.push('/organize/records')">
          查看全部整理 <ArrowRight class="h-3 w-3" />
        </button>
        <button type="button" class="inline-flex items-center gap-0.5 text-[12px] font-medium text-[var(--apple-gold)] hover:opacity-80 cursor-pointer" @click="router.push('/organize/directories')">
          目录监控 <ArrowRight class="h-3 w-3" />
        </button>
      </div>
    </div>

    <ManualOrganizeDrawer v-model:open="quickOrganizeOpen" :context="quickOrganizeCtx" @applied="loadRecentOrganize" />
  </div>

  <!-- Storage Distribution Panel (macOS Storage Style) -->
  <div
    v-if="section === 'storage' || section === 'both'"
    class="satin-panel flex h-full flex-col justify-between rounded-[22px] border border-[var(--apple-hairline)] bg-[var(--apple-surface)] p-4 shadow-[var(--apple-shadow-card)]"
  >
    <div>
      <!-- Header -->
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--apple-hairline)] pb-2.5">
        <div class="flex items-center gap-2.5">
          <span class="flex h-7 w-7 items-center justify-center rounded-[9px] bg-sky-500/12 text-sky-600 dark:text-sky-400">
            <HardDrive class="h-3.5 w-3.5" />
          </span>
          <div>
            <div class="text-[15px] font-semibold tracking-[-0.02em] text-[hsl(var(--foreground))]">存储空间分布</div>
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">
              {{ storageSummary?.capacity_account_count ?? 0 }} 个容量监控账号
            </div>
          </div>
        </div>

        <div class="flex items-center gap-1.5">
          <span
            class="inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 text-[11px] font-semibold"
            :class="(storageSummary?.warning_account_count || 0) > 0
              ? 'bg-rose-500/12 text-rose-600 dark:text-rose-400'
              : (storageSummary?.account_count || 0) === 0
                ? 'bg-[var(--apple-recessed)] text-[hsl(var(--muted-foreground))]'
                : 'bg-emerald-500/12 text-emerald-700 dark:text-emerald-400'"
          >
            <AlertTriangle v-if="(storageSummary?.warning_account_count || 0) > 0" class="h-3 w-3" />
            {{
              (storageSummary?.warning_account_count || 0) > 0
                ? `${storageSummary?.warning_account_count} 账号预警`
                : (storageSummary?.account_count || 0) === 0
                  ? '尚未连接网盘'
                  : '存储健康 · 0 预警'
            }}
          </span>
          <button
            type="button"
            class="inline-flex h-7 w-7 items-center justify-center rounded-full text-[hsl(var(--muted-foreground))] transition hover:bg-[var(--apple-recessed)] hover:text-[hsl(var(--foreground))] cursor-pointer"
            title="刷新容量快照"
            :disabled="dash.capacityRefreshing.value"
            @click="handleRefreshStorage"
          >
            <RefreshCw class="h-3.5 w-3.5" :class="dash.capacityRefreshing.value ? 'animate-spin' : ''" />
          </button>
        </div>
      </div>

      <!-- Total Used Hero -->
      <div class="mt-2.5 flex items-end justify-between gap-2">
        <div>
          <div class="mb-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">多网盘汇总已用</div>
          <div class="text-[24px] leading-none font-bold tracking-[-0.03em] tabular-nums text-[hsl(var(--foreground))]">
            {{ storageSummary?.total_used_space != null ? formatBytes(storageSummary.total_used_space) : '—' }}
            <small class="ml-1 text-[12.5px] font-medium text-[hsl(var(--muted-foreground))]">
              / {{ storageSummary?.total_space != null ? formatBytes(storageSummary.total_space) : '—' }}
            </small>
          </div>
        </div>
        <div class="text-right">
          <span class="inline-flex rounded-full bg-[var(--apple-recessed)] px-2 py-0.5 text-[11px] font-semibold text-[hsl(var(--muted-foreground))]">
            剩余可用 {{ remainingSpaceText }}
          </span>
          <div class="mt-1 text-[11px] tabular-nums text-[hsl(var(--muted-foreground))]">
            总使用率 <strong class="text-[hsl(var(--foreground))]">{{ formatPercent(storageSummary?.usage_ratio) }}</strong>
          </div>
        </div>
      </div>

      <!-- True Per-Drive Segmented Bar -->
      <div class="mt-2">
        <div class="flex h-[9px] gap-[2px] overflow-hidden rounded-full bg-[var(--apple-recessed)] p-[1.5px]">
          <div
            v-for="seg in storageSegments"
            :key="seg.id"
            class="h-full rounded-[3px] first:rounded-l-full last:rounded-r-full transition-all"
            :style="{ width: `${seg.widthPct}%`, backgroundColor: seg.color }"
            :title="`${seg.name} ${seg.usedText}`"
          />
        </div>
      </div>

      <!-- Per-Drive Detail Grid (M: 2x2 compact / L: 1-col scrollable / S: hidden) -->
      <div
        v-if="visibleStorageAccounts.length"
        class="my-2.5 grid gap-2"
        :class="size === 'L' ? 'max-h-72 grid-cols-1 overflow-y-auto pr-1' : 'grid-cols-1 sm:grid-cols-2'"
      >
        <div
          v-for="acc in visibleStorageAccounts"
          :key="acc.id"
          class="flex flex-col gap-1.5 rounded-[13px] border border-[var(--apple-hairline)] bg-[var(--apple-recessed)] px-2.5 py-2"
        >
          <div class="flex items-center justify-between gap-1.5 text-[12px]">
            <span class="inline-flex min-w-0 items-center gap-1.5 font-semibold text-[hsl(var(--foreground))]">
              <DriveIcon :code="acc.driveType" :name="acc.name" size="xs" />
              <span class="truncate">{{ acc.name }}</span>
            </span>
            <span
              v-if="acc.shortType && acc.shortType !== acc.name"
              class="shrink-0 rounded-[5px] border border-[var(--apple-hairline)] bg-[var(--apple-surface)] px-1.5 py-0.2 text-[9.5px] font-semibold text-[hsl(var(--muted-foreground))]"
            >
              {{ acc.shortType }}
            </span>
          </div>
          <div class="h-[5px] overflow-hidden rounded-full bg-black/10 dark:bg-white/10">
            <div
              class="h-full rounded-full transition-all"
              :style="{ width: `${acc.pct}%`, backgroundColor: acc.warning ? '#ef4444' : acc.color }"
            />
          </div>
          <div class="flex items-center justify-between text-[11px] tabular-nums text-[hsl(var(--muted-foreground))]">
            <span>{{ acc.total > 0 ? `${formatBytes(acc.used)} / ${formatBytes(acc.total)}` : '暂无容量数据' }}</span>
            <strong :class="acc.warning ? 'text-rose-500' : 'text-[hsl(var(--foreground))]'">
              {{ acc.total > 0 ? `${acc.pct.toFixed(1)}%` : '—' }}
            </strong>
          </div>
        </div>
      </div>
      <div
        v-if="size === 'M' && storageAccounts.length > 4"
        class="mb-1 text-right text-[11px] text-[hsl(var(--muted-foreground))]"
      >
        另有 {{ storageAccounts.length - 4 }} 个网盘账号，
        <button type="button" class="font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer" @click="router.push('/drives')">
          查看全部 →
        </button>
      </div>
      <div v-else-if="dash.capacityLoading.value" class="my-2.5 grid grid-cols-1 gap-2 sm:grid-cols-2">
        <div v-for="i in 2" :key="i" class="h-[62px] animate-pulse rounded-[13px] bg-[hsl(var(--muted)/0.65)]" />
      </div>
      <div v-else-if="size !== 'S' && !storageAccounts.length" class="flex flex-col items-center justify-center gap-2 py-6 text-center text-xs text-[hsl(var(--muted-foreground))]">
        <span>暂未添加网盘账号，添加后可实时汇总多盘容量与预警</span>
        <button
          type="button"
          class="rounded-full bg-[hsl(var(--primary))] px-3.5 py-1.5 text-[11.5px] font-medium text-[hsl(var(--primary-foreground))] transition hover:opacity-90 cursor-pointer"
          @click="router.push('/drives')"
        >
          前往添加网盘
        </button>
      </div>
    </div>

    <!-- Footer -->
    <div class="flex flex-wrap items-center justify-between gap-2 border-t border-[var(--apple-hairline)] pt-2.5 text-[11.5px] text-[hsl(var(--muted-foreground))]">
      <span class="tabular-nums">
        总账号 <strong class="text-[hsl(var(--foreground))]">{{ storageSummary?.account_count ?? 0 }}</strong>
        · 已启用 <strong class="text-[hsl(var(--foreground))]">{{ storageSummary?.enabled_account_count ?? 0 }}</strong>
        · 预警 <strong :class="(storageSummary?.warning_account_count || 0) > 0 ? 'text-rose-500' : 'text-emerald-600 dark:text-emerald-400'">{{ storageSummary?.warning_account_count ?? 0 }}</strong>
      </span>
      <button
        type="button"
        class="inline-flex items-center gap-0.5 text-[12px] font-medium text-[var(--apple-gold)] hover:opacity-80 cursor-pointer"
        @click="router.push('/drives')"
      >
        管理网盘账号与空间 <ArrowUpRight class="h-3 w-3" />
      </button>
    </div>
  </div>
</template>
