<script setup lang="ts">
import { computed, ref } from 'vue'
import type { TaskItem } from '@/types/tasks'
import type { ResolvedTaskAccount } from '@/utils/taskAccount'
import { getDriveTypeLabel } from '@/utils/driveType'
import { previewTaskTransferPlan, triggerTaskAutoSearch, type DramaProgressItem, type TaskTransferPlanResult } from '@/api/opsCenter'
import { flushTaskPendingQualityWait } from '@/api/tasks'
import { formatBytes } from '@/lib/capacity'
import { useToast } from '@/composables/useToast'
import { TASK_RUN, TASK_WRITE } from '@/constants/permissions'
import { useAuthStore } from '@/stores/auth'
import { useQueryClient } from '@tanstack/vue-query'
import { Play, Pencil, Copy, Trash2, Power, Link2, FolderClosed, History, ShieldAlert, Camera, Search, Loader2, Eye, X, RefreshCw, Zap, Clock, Sparkles } from 'lucide-vue-next'

const props = defineProps<{
  task: TaskItem
  /** 任务生效的网盘账号（由页面基于账号列表解析，自动任务解析为默认账号） */
  account?: ResolvedTaskAccount
  progressInfo?: DramaProgressItem
  batchMode?: boolean
  selected?: boolean
}>()

const emit = defineEmits<{
  'run-once': [task: TaskItem]
  edit: [task: TaskItem]
  clone: [task: TaskItem]
  delete: [task: TaskItem]
  'toggle-status': [task: TaskItem]
  'toggle-select': [task: TaskItem, ev: MouseEvent]
  'replace-link': [task: TaskItem]
  'view-logs': [task: TaskItem]
  'quality-flushed': [task: TaskItem]
}>()

function truncate(str: string | undefined | null, len = 40) {
  if (!str) return '-'
  return str.length > len ? str.slice(0, len) + '...' : str
}

import { parseServerDate } from '@/lib/datetime'

function formatTime(dateStr: string | undefined | null) {
  if (!dateStr) return '-'
  try {
    const d = parseServerDate(dateStr)
    if (!d) return dateStr
    return d.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false })
  } catch {
    return dateStr
  }
}

/** 季集编号格式化：普通剧集 S01E08，综艺日期/槽位编码（如 120440 / 20261204）自动转人类可读期号 */
function formatEpisode(season?: number | null, episode?: number | null) {
  const sn = Number(season)
  const ep = Number(episode)
  if (!Number.isFinite(sn) || sn <= 0 || !Number.isFinite(ep) || ep <= 0) return '-'
  if (ep >= 10000000 && ep <= 29991231) {
    const y = Math.floor(ep / 10000)
    const m = Math.floor((ep % 10000) / 100)
    const d = ep % 100
    if (m >= 1 && m <= 12 && d >= 1 && d <= 31) {
      return `${y}-${String(m).padStart(2, '0')}-${String(d).padStart(2, '0')}`
    }
  }
  if (ep >= 10100 && ep <= 123199) {
    const m = Math.floor(ep / 10000)
    const d = Math.floor((ep % 10000) / 100)
    if (m >= 1 && m <= 12 && d >= 1 && d <= 31) {
      return `S${String(sn).padStart(2, '0')} · ${String(m).padStart(2, '0')}-${String(d).padStart(2, '0')}期`
    }
  }
  return `S${String(sn).padStart(2, '0')}E${String(ep).padStart(2, '0')}`
}

const statusLabel = computed(() => {
  if (!props.task.enabled) return '暂停'
  if (props.task.shareurl_ban) return '错误'
  return '运行中'
})

const statusTone = computed(() => {
  if (!props.task.enabled) return 'muted'
  if (props.task.shareurl_ban) return 'danger'
  return 'success'
})

const isEnded = computed(() => props.task.tmdb_is_ended === true || props.task.extra?.ended === true)

const isMovie = computed(() => {
  const mediaType = String(
    props.task.tmdb_media_type || props.task.extra?.media_type || props.task.extra?.tmdb_media_type || '',
  )
    .trim()
    .toLowerCase()
  return mediaType === 'movie'
})

/** 除当前主链接外的其它分享链接数量（每次运行均会逐条转存） */
const backupLinkCount = computed(() => {
  const links = props.task.shareurls || []
  return Math.max(0, links.filter((x) => !x.is_active).length)
})

const banLabel = computed(() => {
  const ban = String(props.task.shareurl_ban || '')
  if (!ban) return ''
  return backupLinkCount.value ? `${ban}（共 ${backupLinkCount.value + 1} 条链接，已全部尝试）` : ban
})

const banTitle = computed(() => banLabel.value)

/** 作品播出/订阅状态：区分 TMDB 作品本身状态（已上映/全集已出）与本任务已转存追平（已完结/完结） */
const airStatusLabel = computed(() => {
  const task = props.task
  if (task.tmdb_media_type !== 'tv') {
    if (task.subscription_completed) return '已完结'
    return isEnded.value ? '已上映' : ''
  }
  if (task.subscription_completed) return '完结'
  if (isEnded.value) return '全集已出'
  if (task.tmdb_status) return '连载'
  return ''
})

/** 更新进度：对齐旧版「最新 / 落后 N 集 / 未知」语义，并补充进度条与季集明细 */
const progress = computed(() => {
  const task = props.task
  if (!(task.tmdb_id && task.tmdb_media_type === 'tv')) return null
  const p = task.drama_update_progress
  let tone: 'latest' | 'behind' | 'unknown' = 'unknown'
  let label = '未知'
  if (p?.available && p.is_latest) {
    tone = 'latest'
    label = '已是最新'
  } else if (p?.available && typeof p.behind_episodes === 'number') {
    const behind = p.behind_episodes
    tone = behind > 0 ? 'behind' : 'latest'
    label = behind > 0 ? `落后 ${behind} 集` : '已是最新'
  }
  const saved = Number(p?.saved_episode) || 0
  const latest = Number(p?.tmdb_episode) || 0
  return {
    tone,
    label,
    pill: tone === 'behind' ? 'warning' : tone === 'latest' ? 'success' : 'muted',
    savedText: formatEpisode(p?.saved_season, p?.saved_episode),
    latestText: formatEpisode(p?.tmdb_season, p?.tmdb_episode),
    hasBar: latest > 0,
    percent: latest > 0 ? Math.min(100, Math.max(0, Math.round((saved / latest) * 100))) : 0,
    snapshot: formatTime(p?.snapshot_captured_at),
    reason: p?.reason || '',
  }
})

/** 进度悬浮详情：已存 / 最新 / 快照时间 / 失败原因 */
const progressTitle = computed(() => {
  const p = progress.value
  if (!p) return ''
  const lines = [`已存：${p.savedText}`, `最新：${p.latestText}`, `快照：${p.snapshot}`]
  if (p.reason) lines.push(`原因：${p.reason}`)
  return lines.join('\n')
})

const EXEC_STATUS_LABEL: Record<string, string> = {
  success: '成功',
  failed: '失败',
  skipped: '跳过',
  running: '运行中',
}

/** 最近一次执行：后端按 started_at 倒序返回，取首项 */
const lastExec = computed(() => {
  const execs = props.task.executions || []
  return execs.length ? execs[0] : null
})

const lastExecLabel = computed(() => {
  const exec = lastExec.value
  if (!exec) return '尚未执行'
  const status = String(exec.status || '').toLowerCase()
  return `${EXEC_STATUS_LABEL[status] || exec.status} · ${formatTime(exec.started_at)}`
})

const lastExecTone = computed(() => {
  const status = String(lastExec.value?.status || '').toLowerCase()
  if (status === 'success') return 'success'
  if (status === 'failed') return 'danger'
  return 'muted'
})

const lastExecTitle = computed(() => {
  const exec = lastExec.value
  if (!exec) return '暂无执行记录'
  const status = String(exec.status || '').toLowerCase()
  const lines = [`状态：${EXEC_STATUS_LABEL[status] || exec.status}`, `开始：${formatTime(exec.started_at)}`]
  if (exec.finished_at) lines.push(`结束：${formatTime(exec.finished_at)}`)
  if (exec.message) lines.push(`信息：${exec.message}`)
  return lines.join('\n')
})

const accountLabel = computed(() => {
  const acc = props.account
  if (!acc) return ''
  if (acc.accountName) return acc.isAuto ? `${acc.accountName}（自动）` : acc.accountName
  return '未识别账号'
})

const preferredAccounts = computed<string[]>(() => {
  const raw = props.task.extra?.preferred_accounts
  if (!Array.isArray(raw)) return []
  return raw.map((x) => String(x || '').trim()).filter(Boolean)
})

const preferredAccountsTitle = computed(() =>
  preferredAccounts.value.length > 1
    ? `多网盘优先级：${preferredAccounts.value.map((n, i) => `#${i + 1} ${n}`).join(' → ')}`
    : '',
)

const syncCount = computed(() => (props.task.sync_task_uids || []).length)
const autoSearchEnabled = computed(() => Boolean(props.task.extra?.auto_search?.enabled))
const isZeroLinkPending = computed(() => !String(props.task.shareurl || '').trim())
const searchingNow = ref(false)
const flushingQuality = ref(false)
const planningTransfer = ref(false)
const transferPlanResult = ref<TaskTransferPlanResult | null>(null)
const { toast } = useToast()
const auth = useAuthStore()
const canWriteTask = computed(() => auth.permissions.includes(TASK_WRITE))
const canRunTask = computed(() => auth.permissions.includes(TASK_RUN))
const queryClient = useQueryClient()

const qualityState = computed(() => {
  const qs = props.task.extra?.quality_state
  return qs && typeof qs === 'object' ? qs : null
})

const pendingWaitCount = computed(() => {
  if (typeof props.progressInfo?.pending_wait_count === 'number') {
    return props.progressInfo.pending_wait_count
  }
  const pending = qualityState.value?.pending_episodes
  return pending && typeof pending === 'object' ? Object.keys(pending).length : 0
})

const upgradedCount = computed(() => {
  if (typeof props.progressInfo?.upgraded_count === 'number') {
    return props.progressInfo.upgraded_count
  }
  const upgraded = qualityState.value?.upgraded_episodes
  return upgraded && typeof upgraded === 'object' ? Object.keys(upgraded).length : 0
})

const hqUnavailableHint = computed(() => {
  if (typeof props.progressInfo?.high_quality_unavailable_hint === 'boolean') {
    return props.progressInfo.high_quality_unavailable_hint
  }
  return Boolean(qualityState.value?.high_quality_unavailable_hint)
})

const earliestWaitDeadlineText = computed(() => {
  const pending = qualityState.value?.pending_episodes
  if (!pending || typeof pending !== 'object') return ''
  const deadlines = Object.values(pending)
    .map((entry) => String(entry?.wait_deadline || '').trim())
    .filter(Boolean)
    .sort()
  if (!deadlines.length) return ''
  return formatTime(deadlines[0])
})

function formatShortClock(isoStr?: string | null): string {
  if (!isoStr) return ''
  try {
    const d = parseServerDate(isoStr)
    if (!d) return isoStr
    return d.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })
  } catch {
    return String(isoStr)
  }
}

const transferPlanNonWaitSkipped = computed(() =>
  (transferPlanResult.value?.skipped_items || []).filter((sk) => sk.action !== 'wait_higher_quality'),
)

function getSkipActionBadge(action?: string): { text: string; cls: string } | null {
  switch (String(action || '')) {
    case 'wait_higher_quality':
      return { text: '等待高画质', cls: 'bg-amber-500/15 text-amber-600 dark:text-amber-300' }
    case 'skip_cam_blocked':
      return { text: '枪版拦截', cls: 'bg-rose-500/15 text-rose-600 dark:text-rose-300' }
    case 'skip_oversize':
      return { text: '超体积拦截', cls: 'bg-orange-500/15 text-orange-600 dark:text-orange-300' }
    case 'skip_dv_excluded':
      return { text: '纯DV拦截', cls: 'bg-purple-500/15 text-purple-600 dark:text-purple-300' }
    case 'skip_existing_quality_ok':
      return { text: '画质已达标', cls: 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-300' }
    default:
      return null
  }
}

async function handleFlushPendingQuality() {
  if (!canRunTask.value || flushingQuality.value) return
  flushingQuality.value = true
  try {
    const res = await flushTaskPendingQualityWait(props.task.id)
    if (res.ok) {
      toast.success(res.message || '已绕过等待窗口执行立刻转存')
    } else {
      toast.error(res.message || '立刻转存未成功完成')
    }
    await queryClient.invalidateQueries({ queryKey: ['tasks'] })
    emit('quality-flushed', props.task)
  } catch (e: any) {
    toast.error(e?.response?.data?.message || e?.message || '立刻转存请求失败')
  } finally {
    flushingQuality.value = false
  }
}

async function handlePlanTransfer() {
  if (planningTransfer.value) return
  planningTransfer.value = true
  try {
    const res = await previewTaskTransferPlan(props.task.id)
    transferPlanResult.value = res
  } catch (e: any) {
    toast.error(e?.response?.data?.message || e?.message || '转存预演失败')
  } finally {
    planningTransfer.value = false
  }
}

async function handleAutoSearchNow() {
  if (searchingNow.value) return
  searchingNow.value = true
  try {
    const res = await triggerTaskAutoSearch(props.task.id)
    if (res.queued || res.already_running) {
      toast.info(res.message || '已提交后台搜源，可在「运行日志 → 进行中」查看实时进度')
    } else if (res.updated) {
      toast.success(`自动搜源命中：${res.new_shareurl || '已更新分享链接'}`)
      await queryClient.invalidateQueries({ queryKey: ['tasks'] })
    } else {
      toast.info(res.message || `暂未发现更新资源（${res.reason || 'no_candidates'}）`)
    }
  } catch (e: any) {
    toast.error(e?.message || '自动搜源失败')
  } finally {
    searchingNow.value = false
  }
}
</script>

<template>
  <article
    class="glass-panel glass-panel--interactive drama-card relative overflow-hidden"
    :class="{
      'drama-card--off': !task.enabled,
      'ring-2 ring-[hsl(var(--primary))]': batchMode && selected,
    }"
  >
    <!-- 标题 + 状态 -->
    <header class="drama-card__head">
      <div class="flex min-w-0 flex-1 items-center gap-2">
        <input
          v-if="batchMode"
          type="checkbox"
          class="h-4 w-4 shrink-0 rounded accent-[hsl(var(--primary))] cursor-pointer"
          :checked="Boolean(selected)"
          @click.stop="emit('toggle-select', task, $event)"
        />
        <h3 class="drama-card__title" :title="task.taskname">{{ task.taskname }}</h3>
      </div>
      <div class="drama-card__tags flex-wrap">
        <span
          v-if="pendingWaitCount > 0"
          class="pill pill--warning inline-flex items-center gap-1"
          :title="earliestWaitDeadlineText ? `当前有 ${pendingWaitCount} 集等待高画质，预计 ${earliestWaitDeadlineText} 兜底转存` : `当前有 ${pendingWaitCount} 集等待高画质`"
        >
          <Clock class="h-2.5 w-2.5" />
          等待高画质 {{ pendingWaitCount }} 集
        </span>
        <span
          v-if="upgradedCount > 0"
          class="pill pill--teal inline-flex items-center gap-1"
          :title="`近期已自动洗版升级 ${upgradedCount} 集`"
        >
          <Sparkles class="h-2.5 w-2.5" />
          已洗版 {{ upgradedCount }} 集
        </span>
        <span
          v-if="hqUnavailableHint"
          class="pill pill--muted"
          title="近期自动搜源暂未发现更高画质版本，已自动放缓重搜频率"
        >
          暂无更高画质源
        </span>
        <span
          v-if="task.extra?.auto_delete_on_complete"
          class="pill pill--muted"
          title="订阅完成后将自动删除本追剧任务（保留网盘文件与 STRM）"
        >
          完结自删
        </span>
        <span v-if="airStatusLabel" class="pill" :class="isEnded ? 'pill--teal' : 'pill--info'">
          {{ airStatusLabel }}
        </span>
        <span class="pill" :class="`pill--${statusTone}`">{{ statusLabel }}</span>
      </div>
    </header>

    <!-- 更新进度 -->
    <div v-if="progress" class="glass-inset drama-card__progress" :title="progressTitle">
      <div class="drama-card__progress-top">
        <span class="pill" :class="`pill--${progress.pill}`">{{ progress.label }}</span>
        <span class="drama-card__episodes">
          <span class="drama-card__episode">{{ progress.savedText }}</span>
          <span class="drama-card__arrow">→</span>
          <span class="drama-card__episode drama-card__episode--target">{{ progress.latestText }}</span>
        </span>
      </div>
      <div v-if="progress.hasBar" class="drama-card__bar">
        <span
          class="drama-card__bar-fill"
          :class="`drama-card__bar-fill--${progress.tone}`"
          :style="{ width: progress.percent + '%' }"
        />
      </div>
      <div class="drama-card__progress-foot">
        <Camera class="h-3 w-3 shrink-0" />
        <span class="truncate">快照 {{ progress.snapshot }}</span>
        <span v-if="progress.reason" class="drama-card__reason truncate">{{ progress.reason }}</span>
      </div>
    </div>
    <div v-else-if="!isMovie" class="glass-inset drama-card__progress drama-card__progress--empty">
      <span class="pill pill--muted">未关联剧集</span>
      <span class="drama-card__hint">关联 TMDB 剧集后可显示更新进度</span>
    </div>

    <!-- 网盘与账号 -->
    <div v-if="account" class="drama-card__account">
      <span class="pill pill--primary">{{ getDriveTypeLabel(account.driveType) }}</span>
      <span
        v-if="accountLabel && accountLabel !== getDriveTypeLabel(account.driveType)"
        class="truncate"
        :title="accountLabel"
      >{{ accountLabel }}</span>
      <span
        v-if="preferredAccounts.length > 1"
        class="pill pill--info shrink-0"
        :title="preferredAccountsTitle"
      >
        +{{ preferredAccounts.length - 1 }} 优先盘
      </span>
      <span v-if="syncCount" class="pill pill--accent" :title="`已关联 ${syncCount} 个同步任务`">
        同步 ×{{ syncCount }}
      </span>
    </div>

    <!-- 来源与保存路径 -->
    <div class="drama-card__meta">
      <div class="drama-card__meta-row" :title="task.shareurl || '零链接自动追剧：将由系统自动搜源回填'">
        <Link2 class="h-3.5 w-3.5 shrink-0" />
        <span class="truncate">{{ task.shareurl ? truncate(task.shareurl, 36) : '零链接（等待自动搜源回填）' }}</span>
        <span v-if="autoSearchEnabled || isZeroLinkPending" class="pill pill--info shrink-0" title="已开启全网盘自动搜源追更">自动搜源</span>
        <span v-if="backupLinkCount" class="pill pill--accent shrink-0" :title="`共 ${backupLinkCount + 1} 条链接，每次运行均会逐条转存`">+{{ backupLinkCount }} 源</span>
      </div>
      <div class="drama-card__meta-row" :title="task.savepath">
        <FolderClosed class="h-3.5 w-3.5 shrink-0" />
        <span class="truncate">{{ task.savepath || '-' }}</span>
      </div>
      <div v-if="task.shareurl_ban" class="drama-card__meta-row drama-card__meta-row--ban justify-between gap-2" :title="banTitle">
        <div class="flex min-w-0 items-center gap-1.5">
          <ShieldAlert class="h-3.5 w-3.5 shrink-0" />
          <span class="truncate">{{ banLabel }}</span>
        </div>
        <button
          type="button"
          class="inline-flex shrink-0 items-center gap-1 rounded-full border border-rose-500/35 bg-rose-500/12 px-2 py-0.5 text-[11px] font-medium text-rose-600 transition hover:bg-rose-500/20 dark:text-rose-300 cursor-pointer"
          title="原地搜出同片名新分享链并直接替换，保留目录与进度"
          @click.stop="emit('replace-link', task)"
        >
          <RefreshCw class="h-3 w-3" />
          一键重搜换链
        </button>
      </div>
    </div>

    <!-- 最近执行 + 操作 -->
    <footer class="drama-card__foot">
      <button
        type="button"
        class="drama-card__exec group inline-flex items-center gap-1 rounded-lg px-1.5 py-0.5 -ml-1.5 text-left transition hover:bg-[hsl(var(--accent)/0.85)] cursor-pointer"
        :class="`drama-card__exec--${lastExecTone}`"
        :title="`${lastExecTitle}\n点击查看追剧执行日志、转存明细与跳过/失败原因`"
        @click.stop="emit('view-logs', task)"
      >
        <History class="h-3.5 w-3.5 shrink-0" />
        <span class="truncate">{{ lastExecLabel }}</span>
        <span class="shrink-0 rounded bg-[hsl(var(--muted)/0.9)] px-1 py-0.5 text-[10px] font-medium text-[hsl(var(--muted-foreground))] transition group-hover:bg-[hsl(var(--primary)/0.14)] group-hover:text-[hsl(var(--primary))]">
          日志
        </span>
      </button>
      <div class="drama-card__actions flex flex-wrap items-center gap-1">
        <!-- v2.59.0: 等待高画质时提供一键跳过窗口立刻转存 -->
        <button
          v-if="canRunTask && pendingWaitCount > 0"
          type="button"
          class="icon-action w-auto gap-1 px-2 text-[11px] border-amber-500/40 bg-amber-500/12 text-amber-700 hover:bg-amber-500/20 dark:text-amber-300 max-md:h-auto max-md:flex-col max-md:gap-0.5 max-md:px-1.5 max-md:py-1"
          aria-label="立刻转存挂起集数"
          title="跳过等待高画质窗口，立刻转存当前挂起版本"
          :disabled="flushingQuality"
          @click="handleFlushPendingQuality"
        >
          <Loader2 v-if="flushingQuality" class="h-3.5 w-3.5 animate-spin" />
          <Zap v-else class="h-3.5 w-3.5" />
          <span class="max-md:text-[10px] max-md:leading-none">立刻转存</span>
        </button>
        <!-- F-064 / F-073 / R2-124: 立即执行一次全网盘自动搜源回填/换链 -->
        <button
          v-if="canWriteTask && (autoSearchEnabled || isZeroLinkPending)"
          type="button"
          class="icon-action w-auto gap-1 px-2 text-[11px] max-md:h-auto max-md:flex-col max-md:gap-0.5 max-md:px-1.5 max-md:py-1"
          aria-label="立即自动搜源换链"
          title="立即自动搜源回填/换链"
          :disabled="searchingNow"
          @click="handleAutoSearchNow"
        >
          <Loader2 v-if="searchingNow" class="h-3.5 w-3.5 animate-spin" />
          <Search v-else class="h-3.5 w-3.5" />
          <span class="max-md:text-[10px] max-md:leading-none">换链</span>
        </button>
        <!-- F-087 / R2-124: 只读转存预演 -->
        <button
          v-if="!isZeroLinkPending"
          type="button"
          class="icon-action w-auto gap-1 px-2 text-[11px] max-md:h-auto max-md:flex-col max-md:gap-0.5 max-md:px-1.5 max-md:py-1"
          aria-label="转存预演"
          title="转存预演（先看会转存什么）"
          :disabled="planningTransfer"
          @click="handlePlanTransfer"
        >
          <Loader2 v-if="planningTransfer" class="h-3.5 w-3.5 animate-spin" />
          <Eye v-else class="h-3.5 w-3.5" />
          <span class="max-md:text-[10px] max-md:leading-none">转存预演</span>
        </button>
        <button
          v-if="canRunTask"
          type="button"
          class="icon-action w-auto gap-1 px-2 text-[11px] max-md:h-auto max-md:flex-col max-md:gap-0.5 max-md:px-1.5 max-md:py-1"
          aria-label="运行一次"
          title="运行一次"
          @click="emit('run-once', task)"
        >
          <Play class="h-3.5 w-3.5" />
          <span class="max-md:text-[10px] max-md:leading-none">运行</span>
        </button>
        <button
          v-if="canWriteTask"
          type="button"
          class="icon-action w-auto gap-1 px-2 text-[11px] max-md:h-auto max-md:flex-col max-md:gap-0.5 max-md:px-1.5 max-md:py-1"
          :class="{ 'icon-action--on': task.enabled }"
          :aria-label="task.enabled ? '暂停任务' : '启用任务'"
          :title="task.enabled ? '暂停' : '启用'"
          @click="emit('toggle-status', task)"
        >
          <Power class="h-3.5 w-3.5" />
          <span class="max-md:text-[10px] max-md:leading-none">{{ task.enabled ? '暂停' : '启用' }}</span>
        </button>
        <button
          v-if="canWriteTask"
          type="button"
          class="icon-action w-auto gap-1 px-2 text-[11px] max-md:h-auto max-md:flex-col max-md:gap-0.5 max-md:px-1.5 max-md:py-1"
          aria-label="克隆副本"
          title="克隆副本"
          @click="emit('clone', task)"
        >
          <Copy class="h-3.5 w-3.5" />
          <span class="max-md:text-[10px] max-md:leading-none">克隆</span>
        </button>
        <button
          v-if="canWriteTask"
          type="button"
          class="icon-action w-auto gap-1 px-2 text-[11px] max-md:h-auto max-md:flex-col max-md:gap-0.5 max-md:px-1.5 max-md:py-1"
          aria-label="编辑任务"
          title="编辑"
          @click="emit('edit', task)"
        >
          <Pencil class="h-3.5 w-3.5" />
          <span class="max-md:text-[10px] max-md:leading-none">编辑</span>
        </button>
        <button
          v-if="canWriteTask"
          type="button"
          class="icon-action icon-action--danger w-auto gap-1 px-2 text-[11px] max-md:h-auto max-md:flex-col max-md:gap-0.5 max-md:px-1.5 max-md:py-1"
          aria-label="删除任务"
          title="删除"
          @click="emit('delete', task)"
        >
          <Trash2 class="h-3.5 w-3.5" />
          <span class="max-md:text-[10px] max-md:leading-none">删除</span>
        </button>
      </div>
    </footer>

    <!-- v2.39.13: 借鉴 MP v2 追剧卡底边细长进度条（追更中=主题色 / 完结=翠绿 / 失效=玫红，hover 显示精确集数与时间） -->
    <div
      class="absolute inset-x-0 bottom-0 h-[3px] bg-[hsl(var(--muted)/0.65)]"
      :title="
        progress
          ? `已转存 ${progress.savedText} / 最新 ${progress.latestText}（${progress.percent}%）· 最近执行：${lastExecLabel}`
          : `${statusLabel} · 最近执行：${lastExecLabel}`
      "
    >
      <div
        class="h-full transition-all duration-300"
        :class="
          task.shareurl_ban
            ? 'bg-rose-500'
            : task.subscription_completed || isEnded
              ? 'bg-emerald-500'
              : !task.enabled
                ? 'bg-[hsl(var(--muted-foreground)/0.4)]'
                : 'bg-[hsl(var(--primary))]'
        "
        :style="{
          width: `${task.shareurl_ban ? 100 : progress?.hasBar ? Math.max(8, progress.percent) : task.subscription_completed ? 100 : 35}%`,
        }"
      />
    </div>

    <!-- F-087 转存预演结果轻量弹窗 -->
    <Teleport to="body">
      <div
        v-if="transferPlanResult"
        class="fixed inset-0 z-[85] flex items-end justify-center modal-backdrop p-2  sm:items-center sm:p-5"
        @click.self="transferPlanResult = null"
      >
        <div class="modal-surface w-full max-w-xl rounded-[24px] p-5 space-y-3 text-xs sm:rounded-[28px]">
          <div class="flex items-start justify-between gap-2">
            <div>
              <h4 class="text-sm font-semibold text-[hsl(var(--foreground))]">
                转存预演：{{ transferPlanResult.taskname }}
              </h4>
              <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                {{ transferPlanResult.message }}
              </p>
            </div>
            <button
              type="button"
              class="rounded-lg p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))]"
              @click="transferPlanResult = null"
            >
              <X class="h-4 w-4" />
            </button>
          </div>
          <div class="grid grid-cols-2 gap-2 sm:grid-cols-4">
            <div class="rounded-xl bg-[hsl(var(--muted)/0.45)] p-2.5">
              <div class="text-[11px] text-[hsl(var(--muted-foreground))]">本次将转存</div>
              <div class="mt-0.5 text-sm font-semibold text-[hsl(var(--foreground))]">
                {{ transferPlanResult.transfer_count }} 个（{{ formatBytes(transferPlanResult.transfer_bytes) }}）
              </div>
              <div
                v-if="(transferPlanResult.upgrade_count ?? 0) > 0"
                class="mt-0.5 text-[10px] font-medium text-teal-600 dark:text-teal-300"
              >
                含洗版升级 {{ transferPlanResult.upgrade_count }} 项
              </div>
            </div>
            <div class="rounded-xl bg-[hsl(var(--muted)/0.45)] p-2.5">
              <div class="text-[11px] text-[hsl(var(--muted-foreground))]">等待高画质</div>
              <div class="mt-0.5 text-sm font-semibold text-amber-600 dark:text-amber-400">
                {{ transferPlanResult.waiting_count ?? 0 }} 个
              </div>
              <div
                v-if="transferPlanResult.wait_deadline"
                class="mt-0.5 text-[10px] text-[hsl(var(--muted-foreground))]"
              >
                兜底 {{ formatShortClock(transferPlanResult.wait_deadline) }}
              </div>
            </div>
            <div class="rounded-xl bg-[hsl(var(--muted)/0.45)] p-2.5">
              <div class="text-[11px] text-[hsl(var(--muted-foreground))]">库内已入库跳过</div>
              <div class="mt-0.5 text-sm font-semibold text-emerald-500">
                {{ transferPlanResult.skipped_library_count }} 个
              </div>
            </div>
            <div class="rounded-xl bg-[hsl(var(--muted)/0.45)] p-2.5">
              <div class="text-[11px] text-[hsl(var(--muted-foreground))]">目标存在 / 过滤</div>
              <div class="mt-0.5 text-sm font-semibold text-amber-500">
                {{ transferPlanResult.skipped_dest_count }} / {{ transferPlanResult.skipped_filter_count + (transferPlanResult.skipped_quality_count ?? 0) }}
              </div>
            </div>
          </div>
          <div v-if="transferPlanResult.items_to_transfer.length" class="space-y-1">
            <div class="font-medium text-[hsl(var(--foreground))]">拟转存文件（前 {{ transferPlanResult.items_to_transfer.length }} 项）</div>
            <div class="max-h-44 overflow-y-auto rounded-xl border border-[hsl(var(--border)/0.7)] divide-y divide-[hsl(var(--border)/0.5)]">
              <div
                v-for="it in transferPlanResult.items_to_transfer"
                :key="it.fid || it.name"
                class="flex flex-wrap items-center justify-between gap-2 px-2.5 py-1.5"
              >
                <div class="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
                  <span class="truncate">{{ it.rel_path || it.name }}</span>
                  <span
                    v-if="it.action === 'upgrade_replace'"
                    class="shrink-0 rounded-full bg-teal-500/15 px-1.5 py-0.5 text-[10px] font-medium text-teal-700 dark:text-teal-300"
                    :title="it.replace_old_name ? `将替换旧文件：${it.replace_old_name}` : '高画质洗版升级'"
                  >
                    ✨ 洗版 {{ it.replace_old_quality || '旧版' }} → {{ it.quality_label || it.quality || '高画质' }}
                  </span>
                  <span
                    v-else-if="(it.quality_label || it.quality) && (it.quality_label || it.quality) !== 'unknown'"
                    class="shrink-0 rounded-full bg-[hsl(var(--primary)/0.12)] px-1.5 py-0.5 text-[10px] font-medium text-[hsl(var(--primary))]"
                  >
                    {{ it.quality_label || it.quality }}
                  </span>
                </div>
                <span class="shrink-0 text-[hsl(var(--muted-foreground))]">{{ formatBytes(it.size) }}</span>
              </div>
            </div>
          </div>
          <div v-else-if="!(transferPlanResult.waiting_items?.length)" class="rounded-xl bg-emerald-500/10 px-3 py-2 text-emerald-600 dark:text-emerald-400">
            所有集数均已入库或已存在，本次运行无需转存任何新文件。
          </div>
          <div v-if="transferPlanResult.waiting_items?.length" class="space-y-1">
            <div class="font-medium text-amber-600 dark:text-amber-400">
              等待高画质挂起（{{ transferPlanResult.waiting_items.length }} 项）
            </div>
            <div class="max-h-32 overflow-y-auto rounded-xl border border-amber-500/35 bg-amber-500/5 divide-y divide-amber-500/20">
              <div
                v-for="(wt, idx) in transferPlanResult.waiting_items.slice(0, 30)"
                :key="`${wt.fid || wt.name}-${idx}`"
                class="flex flex-wrap items-center justify-between gap-2 px-2.5 py-1.5 text-[11px]"
              >
                <div class="flex min-w-0 flex-1 items-center gap-1.5">
                  <span class="shrink-0 rounded-full bg-amber-500/20 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 dark:text-amber-300">
                    等待高画质
                  </span>
                  <span class="truncate text-[hsl(var(--foreground))]">{{ wt.rel_path || wt.name }}</span>
                </div>
                <span class="shrink-0 text-[10px] text-amber-700 dark:text-amber-300">
                  {{ wt.quality_label || wt.quality || '-' }}{{ wt.wait_deadline ? ` · 兜底 ${formatShortClock(wt.wait_deadline)}` : '' }}
                </span>
              </div>
            </div>
          </div>
          <div v-if="transferPlanNonWaitSkipped.length" class="space-y-1">
            <div class="font-medium text-[hsl(var(--muted-foreground))]">已跳过明细（前 {{ Math.min(transferPlanNonWaitSkipped.length, 30) }} 项）</div>
            <div class="max-h-32 overflow-y-auto rounded-xl border border-[hsl(var(--border)/0.6)] divide-y divide-[hsl(var(--border)/0.4)]">
              <div
                v-for="(sk, idx) in transferPlanNonWaitSkipped.slice(0, 30)"
                :key="`${sk.name}-${idx}`"
                class="flex flex-wrap items-center justify-between gap-2 px-2.5 py-1 text-[11px]"
              >
                <div class="flex min-w-0 flex-1 items-center gap-1.5">
                  <span
                    v-if="getSkipActionBadge(sk.action)"
                    class="shrink-0 rounded-full px-1.5 py-0.5 text-[10px] font-medium"
                    :class="getSkipActionBadge(sk.action)!.cls"
                  >
                    {{ getSkipActionBadge(sk.action)!.text }}
                  </span>
                  <span class="truncate text-[hsl(var(--muted-foreground))]">{{ sk.name }}</span>
                </div>
                <span class="shrink-0 text-amber-600 dark:text-amber-400">{{ sk.reason }}</span>
              </div>
            </div>
          </div>
        </div>
      </div>
    </Teleport>
  </article>
</template>

<style scoped>
/* 卡片外观（毛玻璃底 / 高光 / 悬停浮起）由全局 .glass-panel 提供，此处只负责布局 */
.drama-card {
  display: flex;
  flex-direction: column;
  gap: 0.7rem;
  padding: 0.95rem 1rem 0.8rem;
}

.drama-card--off {
  opacity: 0.72;
}

.drama-card__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 0.5rem;
}

.drama-card__title {
  flex: 1;
  min-width: 0;
  font-size: 0.9rem;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: hsl(var(--foreground));
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.drama-card__tags {
  display: flex;
  align-items: center;
  gap: 0.3rem;
  flex-shrink: 0;
}

.drama-card__progress {
  display: flex;
  flex-direction: column;
  gap: 0.4rem;
  padding: 0.55rem 0.65rem;
}

.drama-card__progress--empty {
  flex-direction: row;
  align-items: center;
  gap: 0.45rem;
}

.drama-card__progress-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem;
}

.drama-card__episodes {
  display: inline-flex;
  align-items: center;
  gap: 0.25rem;
  font-size: 0.7rem;
  font-variant-numeric: tabular-nums;
  color: hsl(var(--foreground) / 0.7);
}

.drama-card__episode {
  font-weight: 600;
}

.drama-card__episode--target {
  color: hsl(var(--foreground));
}

.drama-card__arrow {
  opacity: 0.6;
}

.drama-card__bar {
  position: relative;
  height: 5px;
  border-radius: 9999px;
  background: hsl(var(--border) / 0.8);
  overflow: hidden;
}

.drama-card__bar-fill {
  display: block;
  height: 100%;
  border-radius: 9999px;
  transition: width 0.4s cubic-bezier(0.32, 0.72, 0, 1);
}

.drama-card__bar-fill--latest {
  background: linear-gradient(90deg, hsl(145 63% 52%), hsl(160 70% 45%));
}

.drama-card__bar-fill--behind {
  background: linear-gradient(90deg, hsl(35 95% 58%), hsl(20 90% 55%));
}

.drama-card__bar-fill--unknown {
  background: hsl(var(--muted-foreground) / 0.5);
}

.drama-card__progress-foot {
  display: flex;
  align-items: center;
  gap: 0.3rem;
  min-width: 0;
  font-size: 0.68rem;
  color: hsl(var(--foreground) / 0.62);
}

.drama-card__reason {
  color: hsl(35 90% 42%);
}

.drama-card__hint {
  font-size: 0.68rem;
  color: hsl(var(--foreground) / 0.62);
}

.drama-card__account {
  display: flex;
  align-items: center;
  gap: 0.35rem;
  min-width: 0;
  font-size: 0.72rem;
  color: hsl(var(--foreground) / 0.72);
}

.drama-card__meta {
  display: flex;
  flex-direction: column;
  gap: 0.25rem;
  font-size: 0.72rem;
  color: hsl(var(--foreground) / 0.72);
}

.drama-card__meta-row {
  display: flex;
  align-items: center;
  gap: 0.35rem;
  min-width: 0;
}

.drama-card__meta-row--ban {
  color: hsl(0 72% 50%);
}

.drama-card__foot {
  margin-top: auto;
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 0.4rem 0.5rem;
  padding-top: 0.5rem;
  border-top: 1px solid hsl(var(--border));
}

.drama-card__exec {
  display: inline-flex;
  align-items: center;
  gap: 0.3rem;
  flex: 1 1 auto;
  min-width: 0;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  font-size: 0.7rem;
  color: hsl(var(--foreground) / 0.7);
}

.drama-card__exec--success {
  color: hsl(145 63% 38%);
}

.drama-card__exec--danger {
  color: hsl(0 72% 50%);
}

/* R2-153: 操作栏不再整体钉死，窄卡片时自动换行；按钮内容允许收缩成省略号，
   避免 8 个文字按钮把「最近执行」挤成 0 宽或冲出卡片边界（无固定断点、无魔法 px）。*/
.drama-card__actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 0.1rem;
  flex: 0 1 auto;
  min-width: 0;
  margin-left: auto;
}
</style>
