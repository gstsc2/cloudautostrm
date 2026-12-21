<script setup lang="ts">
import { computed, ref } from 'vue'
import { useQueryClient } from '@tanstack/vue-query'
import type { TaskItem } from '@/types/tasks'
import type { DramaProgressItem } from '@/api/opsCenter'
import { flushTaskPendingQualityWait } from '@/api/tasks'
import type { ResolvedTaskAccount } from '@/utils/taskAccount'
import { getDriveTypeLabel } from '@/utils/driveType'
import {
  computeDramaProgressDisplay,
  scheduledCheckHint,
  formatExecStatusLabel,
  formatTaskTime as formatTime,
} from './dramaProgressDisplay'
import { eventSummary, safeLogText, searchHint } from './taskActivity'
import { TASK_READ, TASK_RUN, TASK_WRITE } from '@/constants/permissions'
import { useAuthStore } from '@/stores/auth'
import { useToast } from '@/composables/useToast'
import {
  Play, Pencil, Copy, Trash2, Power, FolderClosed, ShieldAlert, RefreshCw, Zap, Loader2, Clock, Sparkles,
} from 'lucide-vue-next'

const auth = useAuthStore()
const canWriteTask = computed(() => auth.permissions.includes(TASK_WRITE))
const canRunTask = computed(() => auth.permissions.includes(TASK_RUN))
const { toast } = useToast()
const queryClient = useQueryClient()
const flushingQuality = ref(false)

const props = defineProps<{
  task: TaskItem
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
  'check-records': [task: TaskItem]
  'quality-flushed': [task: TaskItem]
}>()

const isEnded = computed(() => props.task.tmdb_is_ended === true || props.task.extra?.ended === true)

const isMovie = computed(() => {
  const mt = String(props.task.tmdb_media_type || props.task.extra?.media_type || props.task.extra?.tmdb_media_type || '').trim().toLowerCase()
  return mt === 'movie'
})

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

const progress = computed(() => computeDramaProgressDisplay(props.task, props.progressInfo))
const checkHint = computed(() => scheduledCheckHint(props.task))
const canCheckRecords = computed(() => !props.batchMode && !isMovie.value
  && props.task.task_type === 'drama' && auth.permissions.includes(TASK_READ))

const lastExec = computed(() => {
  const execs = props.task.executions || []
  return execs.length ? execs[0] : null
})

const lastExecStatus = computed(() => String(lastExec.value?.status || '').toLowerCase())
const searchStage = computed(() => {
  const hint = searchHint(props.task)
  if (hint === '搜源中…' || hint === '待搜源') return hint
  if (hint !== '已找到分享链接') return ''
  const searched = props.task.extra?.auto_search?.last_auto_search_at
  if (lastExec.value && searched && Date.parse(searched) <= Date.parse(lastExec.value.started_at)) return ''
  return hint
})
const lastExecText = computed(() => {
  if (!lastExec.value) return '未执行'
  return `${formatExecStatusLabel(lastExecStatus.value)} · ${formatTime(lastExec.value.started_at)}`
})

const driveLabel = computed(() => (props.account?.driveType ? getDriveTypeLabel(props.account.driveType) : ''))
const isZeroLinkAutoAccount = computed(
  () =>
    !String(props.task.shareurl || '').trim()
    && !String(props.task.account_name || '').trim()
    && !props.account?.accountName,
)
const accountLabel = computed(() => {
  const acc = props.account
  if (acc?.accountName) {
    if (acc.isAuto) {
      return driveLabel.value && acc.accountName === driveLabel.value ? '自动' : `${acc.accountName}(自动)`
    }
    return acc.accountName
  }
  if (isZeroLinkAutoAccount.value) return '按全局网盘顺位匹配'
  return '未识别'
})
const showAccountLabel = computed(() => Boolean(accountLabel.value && (!driveLabel.value || accountLabel.value !== driveLabel.value)))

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

const backupCount = computed(() => Math.max(0, (props.task.shareurls || []).filter((x) => !x.is_active).length))
const isDynamicSearchTask = computed(() => Boolean((props.task.extra as any)?.dynamic_search_each_run))
const hasMagnetFallback = computed(() => Boolean((props.task.extra as any)?.magnet_fallback_enabled))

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
</script>

<template>
  <div
    class="group flex flex-col gap-2 px-4 py-2.5 transition-colors hover:bg-[hsl(var(--accent)/0.45)] md:grid md:grid-cols-[minmax(190px,1.5fr)_minmax(160px,1.2fr)_minmax(150px,1fr)_minmax(125px,0.85fr)_auto] md:items-center md:gap-3"
    :class="[!task.enabled ? 'opacity-65' : '', batchMode && selected ? 'bg-[hsl(var(--primary)/0.07)]' : '']"
  >
    <!-- 1. 任务名与状态（上下双行：首行全宽完整显示片名，次行收拢状态与洗版徽章，避免片名被挤残） -->
    <div class="min-w-0 flex flex-col gap-1">
      <div class="min-w-0 flex items-center gap-2">
        <input
          v-if="batchMode"
          type="checkbox"
          class="h-4 w-4 shrink-0 rounded accent-[hsl(var(--primary))] cursor-pointer"
          :checked="Boolean(selected)"
          @click.stop="emit('toggle-select', task, $event)"
        />
        <span
          class="h-2 w-2 shrink-0 rounded-full"
          :class="!task.enabled ? 'bg-slate-400' : task.shareurl_ban ? 'bg-red-500' : 'bg-emerald-500'"
          :title="!task.enabled ? '已暂停' : task.shareurl_ban ? `失效：${safeLogText(task.shareurl_ban) || '分享链接不可用'}` : '运行中'"
        />
        <button
          type="button"
          class="min-w-0 flex-1 truncate text-left text-sm font-medium text-[hsl(var(--foreground))]"
          :class="canWriteTask ? 'hover:text-[hsl(var(--primary))] cursor-pointer' : 'cursor-default'"
          :title="task.taskname"
          @click="canWriteTask && emit('edit', task)"
        >
          {{ task.taskname }}
        </button>
      </div>
      <div
        v-if="pendingWaitCount > 0 || upgradedCount > 0 || hqUnavailableHint || (task.shareurl_ban && canWriteTask) || airStatusLabel || isDynamicSearchTask || backupCount > 0"
        class="flex flex-wrap items-center gap-1 pl-4"
      >
        <span
          v-if="pendingWaitCount > 0"
          class="inline-flex items-center gap-0.5 rounded-full bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-600 dark:text-amber-300"
          :title="`当前有 ${pendingWaitCount} 集等待高画质`"
        >
          <Clock class="h-2.5 w-2.5" />
          等待高画质 {{ pendingWaitCount }} 集
        </span>
        <span
          v-if="upgradedCount > 0"
          class="inline-flex items-center gap-0.5 rounded-full bg-teal-500/15 px-1.5 py-0.5 text-[10px] font-medium text-teal-600 dark:text-teal-300"
          :title="`已自动洗版升级 ${upgradedCount} 集`"
        >
          <Sparkles class="h-2.5 w-2.5" />
          已洗版 {{ upgradedCount }} 集
        </span>
        <span
          v-if="hqUnavailableHint"
          class="rounded-full bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]"
          title="近期自动搜源暂未发现更高画质版本"
        >
          暂无更高画质源
        </span>
        <button
          v-if="task.shareurl_ban && canWriteTask"
          type="button"
          class="inline-flex items-center gap-0.5 rounded-full bg-red-500/15 px-1.5 py-0.5 text-[10px] font-medium text-red-500 hover:bg-red-500/25 cursor-pointer"
          :title="`失效：${safeLogText(task.shareurl_ban) || '分享链接不可用'}（点击一键重搜换链）`"
          @click.stop="emit('replace-link', task)"
        >
          <ShieldAlert class="h-3 w-3" />
          <RefreshCw class="h-2.5 w-2.5" />
          换链
        </button>
        <span
          v-if="airStatusLabel"
          class="rounded-full px-1.5 py-0.5 text-[10px] font-medium"
          :class="isEnded ? 'bg-teal-500/15 text-teal-600 dark:text-teal-400' : 'bg-sky-500/15 text-sky-600 dark:text-sky-400'"
        >
          {{ airStatusLabel }}
        </span>
        <span
          v-if="isDynamicSearchTask"
          class="rounded-full bg-sky-500/15 px-1.5 py-0.5 text-[10px] font-medium text-sky-600 dark:text-sky-300"
          title="动态按缺集搜源追更"
        >
          动态搜源{{ hasMagnetFallback ? ' · 磁力兜底' : '' }}
        </span>
        <span
          v-else-if="backupCount > 0"
          class="rounded-full bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]"
          :title="`主链接 + ${backupCount} 条备用链接`"
        >
          +{{ backupCount }}链
        </span>
      </div>
    </div>

    <!-- 2. 账号与保存路径 -->
    <div class="min-w-0 flex flex-col gap-0.5 text-xs">
      <div class="flex items-center gap-1.5 min-w-0">
        <template v-if="isZeroLinkAutoAccount">
          <span class="pill pill--info shrink-0 px-1.5 py-0.5 text-[10px]">自动选号</span>
          <span
            class="truncate text-[hsl(var(--muted-foreground))]"
            title="零链接任务执行时将按全局网盘顺位自动匹配账号"
          >按全局网盘顺位匹配</span>
        </template>
        <template v-else>
          <span
            v-if="driveLabel"
            class="shrink-0 rounded bg-[hsl(var(--primary)/0.12)] px-1.5 py-0.5 text-[10px] font-medium text-[hsl(var(--primary))]"
          >
            {{ driveLabel }}
          </span>
          <span
            v-if="showAccountLabel"
            class="truncate text-[hsl(var(--foreground)/0.85)]"
            :title="accountLabel"
          >{{ accountLabel }}</span>
        </template>
        <span
          v-if="preferredAccounts.length > 1"
          class="shrink-0 rounded bg-sky-500/15 px-1.5 py-0.5 text-[10px] font-medium text-sky-600 dark:text-sky-400"
          :title="preferredAccountsTitle"
        >
          +{{ preferredAccounts.length - 1 }}
        </span>
      </div>
      <div class="flex items-center gap-1 min-w-0 text-[11px] text-[hsl(var(--muted-foreground))]" :title="task.savepath">
        <FolderClosed class="h-3 w-3 shrink-0" />
        <span class="truncate font-mono">{{ task.savepath || '-' }}</span>
      </div>
    </div>

    <!-- 3. 更新进度 -->
    <div class="min-w-0 text-xs" :title="progress?.tooltip || ''">
      <template v-if="progress">
        <div class="flex flex-wrap items-center gap-1.5">
          <span
            v-if="progress.showStatus"
            class="shrink-0 rounded-full px-1.5 py-0.5 text-[10px] font-medium"
            :class="
              progress.tone === 'latest'
                ? 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400'
                : progress.pill === 'warning'
                  ? 'bg-amber-500/15 text-amber-600 dark:text-amber-400'
                  : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'
            "
          >
            {{ progress.compactLabel }}
          </span>
          <span v-if="progress.summaryText" class="text-balance tabular-nums text-[11px] text-[hsl(var(--muted-foreground))]">
            {{ progress.summaryText }}
          </span>
        </div>
        <div
          v-if="progress.hasBar"
          class="mt-1 h-1 w-full max-w-[140px] overflow-hidden rounded-full bg-[hsl(var(--muted))]"
        >
          <div
            class="h-full rounded-full bg-gradient-to-r from-[hsl(var(--primary))] to-[hsl(var(--primary-end))]"
            :style="{ width: `${progress.percent}%` }"
          />
        </div>
        <p v-if="progress.reason" class="mt-1 text-[11px]" :class="progress.warning ? 'text-amber-700 dark:text-amber-300' : 'text-[hsl(var(--muted-foreground))]'">
          {{ progress.reason }}
        </p>
      </template>
      <span v-else-if="isMovie" class="text-[11px] text-[hsl(var(--muted-foreground))]">单片电影</span>
      <span v-else class="text-[11px] text-[hsl(var(--muted-foreground))]">未关联 TMDB</span>
      <p v-if="checkHint" class="mt-1 flex items-center gap-1 text-[11px] text-[hsl(var(--muted-foreground))]">
        <Clock class="h-3 w-3 shrink-0" />{{ checkHint }}
      </p>
      <button
        v-if="canCheckRecords" type="button" title="查看当前模式并核对分集记录"
        class="mt-1 rounded-full bg-[hsl(var(--primary)/0.12)] px-2 py-1 text-[11px] font-medium hover:bg-[hsl(var(--primary)/0.22)] cursor-pointer"
        @click.stop="emit('check-records', task)"
      >核对分集记录</button>
    </div>

    <!-- 4. 最近执行（点击查看追剧执行日志） -->
    <button
      type="button"
      class="inline-flex min-w-0 flex-wrap items-center gap-1 rounded-md px-1.5 py-0.5 -ml-1.5 text-left text-[11px] transition hover:bg-[hsl(var(--accent))] cursor-pointer"
      :class="
        lastExecStatus === 'success'
          ? 'text-emerald-600 dark:text-emerald-400'
          : lastExecStatus === 'failed'
            ? 'text-red-500'
            : 'text-[hsl(var(--muted-foreground))]'
      "
      :title="`${lastExec ? eventSummary(lastExec) : searchStage || lastExecText}（点击查看追剧日志）`"
      @click="emit('view-logs', task)"
    >
      <span v-if="searchStage" class="rounded-full bg-[hsl(var(--primary)/0.12)] px-1.5 py-0.5 text-[hsl(var(--primary))]">{{ searchStage }}</span>
      <span v-if="lastExec || !searchStage" class="truncate">{{ lastExecText }}</span>
      <span class="shrink-0 rounded bg-[hsl(var(--muted))] px-1 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">日志</span>
    </button>

    <!-- 5. 快捷操作 -->
    <div class="flex shrink-0 flex-wrap items-center justify-end gap-1">
      <button
        v-if="canRunTask && pendingWaitCount > 0"
        type="button"
        class="inline-flex h-7 items-center gap-1 rounded-lg border border-amber-500/40 bg-amber-500/12 px-2 text-[11px] font-medium text-amber-700 transition hover:bg-amber-500/20 disabled:opacity-50 dark:text-amber-300 cursor-pointer"
        title="跳过等待高画质窗口，立刻转存当前挂起版本"
        :disabled="flushingQuality"
        @click="handleFlushPendingQuality"
      >
        <Loader2 v-if="flushingQuality" class="h-3 w-3 animate-spin" />
        <Zap v-else class="h-3 w-3" />
        <span>立刻转存</span>
      </button>
      <button
        v-if="canRunTask"
        type="button"
        class="icon-action h-7 w-7 text-[hsl(var(--primary))] hover:bg-[hsl(var(--primary)/0.12)]"
        title="运行一次"
        @click="emit('run-once', task)"
      >
        <Play class="h-3.5 w-3.5" />
      </button>
      <button
        v-if="canWriteTask"
        type="button"
        class="icon-action h-7 w-7"
        title="编辑任务"
        @click="emit('edit', task)"
      >
        <Pencil class="h-3.5 w-3.5" />
      </button>
      <button
        v-if="canWriteTask"
        type="button"
        class="icon-action h-7 w-7"
        :class="task.enabled ? 'text-emerald-600 dark:text-emerald-400' : 'text-[hsl(var(--muted-foreground))]'"
        :title="task.enabled ? '暂停任务' : '启用任务'"
        @click="emit('toggle-status', task)"
      >
        <Power class="h-3.5 w-3.5" />
      </button>
      <button
        v-if="canWriteTask"
        type="button"
        class="icon-action h-7 w-7"
        title="克隆任务"
        @click="emit('clone', task)"
      >
        <Copy class="h-3.5 w-3.5" />
      </button>
      <button
        v-if="canWriteTask"
        type="button"
        class="icon-action h-7 w-7 text-red-500 hover:bg-red-500/10"
        title="删除任务"
        @click="emit('delete', task)"
      >
        <Trash2 class="h-3.5 w-3.5" />
      </button>
    </div>
  </div>
</template>
