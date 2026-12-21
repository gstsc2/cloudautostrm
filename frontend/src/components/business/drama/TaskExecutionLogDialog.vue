<script setup lang="ts">
import BaseModal from '@/components/ui/BaseModal.vue'
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { copyToClipboard } from '@/lib/clipboard'
import {
  AlertCircle,
  CheckCircle2,
  Clock,
  Copy,
  FileVideo,
  History,
  Loader2,
  RefreshCw,
  ScrollText,
  SkipForward,
  X,
} from 'lucide-vue-next'
import {
  fetchTaskExecutionFiles,
  fetchTaskExecutionLogs,
  fetchTaskExecutions,
  type TaskExecutionFileItem,
  type TaskExecutionLogEntry,
} from '@/api/tasks'
import { fetchOperationLogDetail } from '@/api/opsCenter'
import type { TaskExecutionItem, TaskItem } from '@/types/tasks'
import { activitySource, eventLabel, eventSummary, isTransfer, repairReceipt, safeLogText, searchHint } from './taskActivity'
import { formatBytes } from '@/lib/capacity'
import { parseServerDate } from '@/lib/datetime'
import { useToast } from '@/composables/useToast'

const props = defineProps<{
  open: boolean
  task: TaskItem | null
}>()

const emit = defineEmits<{
  'update:open': [val: boolean]
}>()

const { toast } = useToast()

const loadingExecs = ref(false)
const execError = ref('')
const executions = ref<TaskExecutionItem[]>([])
const isSearchingNow = computed(() => Boolean(props.task && searchHint(props.task) === '搜源中…'))
const selectedExecId = ref<number | null>(null)

const detailTab = ref<'files' | 'logs'>('files')
const loadingDetail = ref(false)
const files = ref<TaskExecutionFileItem[]>([])
const logs = ref<TaskExecutionLogEntry[]>([])
const fileFilter = ref<'all' | 'saved' | 'skipped' | 'failed'>('all')
const onlyWarnErr = ref(false)

const STATUS_META: Record<string, { label: string; cls: string }> = {
  success: { label: '成功', cls: 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300' },
  skipped: { label: '跳过', cls: 'bg-slate-500/15 text-slate-600 dark:text-slate-300' },
  partial: { label: '部分失败', cls: 'bg-amber-500/15 text-amber-700 dark:text-amber-300' },
  failed: { label: '失败', cls: 'bg-rose-500/15 text-rose-700 dark:text-rose-300' },
  running: { label: '运行中', cls: 'bg-sky-500/15 text-sky-700 dark:text-sky-300' },
}

const FILE_STATUS_META: Record<string, { label: string; cls: string }> = {
  saved: { label: '已转存', cls: 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300' },
  success: { label: '已转存', cls: 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300' },
  renamed: { label: '已重命名', cls: 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300' },
  skipped: { label: '跳过', cls: 'bg-slate-500/15 text-slate-600 dark:text-slate-300' },
  failed: { label: '失败', cls: 'bg-rose-500/15 text-rose-700 dark:text-rose-300' },
}

function statusMeta(item: TaskExecutionItem) {
  const key = item.status.toLowerCase()
  if (key === 'partial' && item.event_kind === 'auto_search') {
    return { ...STATUS_META.partial, label: '未找到新链接' }
  }
  return STATUS_META[key] || { label: '未知', cls: 'bg-slate-500/15 text-slate-600 dark:text-slate-300' }
}

function fileStatusMeta(st?: string | null) {
  const key = String(st || '').toLowerCase()
  return FILE_STATUS_META[key] || { label: st || '未知', cls: 'bg-slate-500/15 text-slate-600 dark:text-slate-300' }
}

function formatDateTime(raw?: string | null) {
  if (!raw) return '-'
  const d = parseServerDate(raw)
  if (!d) return raw
  return d.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  })
}

function formatDuration(start?: string | null, end?: string | null) {
  if (!start || !end) return ''
  const s = parseServerDate(start)?.getTime()
  const e = parseServerDate(end)?.getTime()
  if (!s || !e || e < s) return ''
  const sec = Math.round((e - s) / 1000)
  if (sec < 60) return `${sec}秒`
  const m = Math.floor(sec / 60)
  const r = sec % 60
  return r > 0 ? `${m}分${r}秒` : `${m}分钟`
}

const selectedExec = computed(() =>
  executions.value.find((x) => x.id === selectedExecId.value) || executions.value[0] || null,
)

// 旧执行记录接口只保留对比字段。负数事件 ID 对应运行日志 ID，按需补读所选事件。
const receipts = ref(new Map<TaskExecutionItem, ReturnType<typeof repairReceipt>>())
const receipt = computed(() => selectedExec.value && receipts.value.get(selectedExec.value))

async function loadActivityReceipt(item: TaskExecutionItem) {
  const cache = receipts.value
  const kind = item.event_kind
  if (cache.has(item) || (kind !== 'auto_search' && kind !== 'share_repair')) return
  const inline = repairReceipt(item)
  cache.set(item, inline)
  if (item.id >= 0 || inline?.rows.length) return
  try {
    const log = await fetchOperationLogDetail(-item.id)
    if (!log || log.id !== -item.id || log.module !== 'drama_' + kind
      || log.target_type !== 'task' || log.target_id !== String(props.task?.id)) return
    // 仅缓存白名单投影，原始日志和额外字段不进入展示状态。
    cache.set(item, repairReceipt(item, log.detail))
  } catch {
    // 老日志可能已清理，保留脱敏摘要。
  }
}

const activitySnapshot = computed(() => {
  const snap = (selectedExec.value?.adapter_snapshot || {}) as Record<string, any>
  const keywords = Array.isArray(snap.keywords)
    ? snap.keywords.map(safeLogText).filter(Boolean)
    : []
  const diff = snap.diff && typeof snap.diff === 'object' ? (snap.diff as Record<string, any>) : null
  const oldSide = activitySource(diff?.old)
  const newSide = activitySource(diff?.new)
  const fetchedTotal = typeof snap.fetched_total === 'number' ? snap.fetched_total : null
  const previewCandidates = typeof snap.preview_candidates === 'number' ? snap.preview_candidates : null
  const blockedCount = typeof snap.blocked_count === 'number' ? snap.blocked_count : null
  const hasStructured = Boolean(
    keywords.length || fetchedTotal !== null || previewCandidates !== null || oldSide || newSide,
  )
  return { keywords, fetchedTotal, previewCandidates, blockedCount, oldSide, newSide, hasStructured }
})

function formatResolutionLabel(raw?: string | null): string {
  const v = String(raw || '').trim()
  if (!v || v.toLowerCase() === 'unknown') return '未标注画质'
  return v
}

const filteredFiles = computed(() => {
  if (fileFilter.value === 'all') return files.value
  return files.value.filter((f) => {
    const st = String(f.status || '').toLowerCase()
    if (fileFilter.value === 'saved') return st === 'saved' || st === 'success' || st === 'renamed'
    return st === fileFilter.value
  })
})

const fileStats = computed(() => {
  let saved = 0
  let skipped = 0
  let failed = 0
  for (const f of files.value) {
    const st = String(f.status || '').toLowerCase()
    if (st === 'saved' || st === 'success' || st === 'renamed') saved++
    else if (st === 'skipped') skipped++
    else if (st === 'failed') failed++
  }
  return { total: files.value.length, saved, skipped, failed }
})

const displayLogLines = computed(() => {
  if (logs.value.length > 0) {
    return logs.value
      .filter((entry) => {
        if (!onlyWarnErr.value) return true
        const lv = String(entry.level || '').toLowerCase()
        return lv === 'error' || lv === 'warning' || lv === 'warn'
      })
      .map((entry) => ({
        key: `v2-${entry.id}`,
        ts: formatDateTime(entry.ts),
        level: String(entry.level || 'info').toLowerCase(),
        stage: safeLogText(entry.stage),
        message: safeLogText(entry.message),
      }))
  }
  const raw = String(selectedExec.value?.run_log || '').trim()
  if (!raw) return []
  return raw
    .split(/\r?\n/)
    .filter((line) => line.trim())
    .map((line, idx) => {
      const lower = line.toLowerCase()
      const level =
        lower.includes('error') || line.includes('失败') || line.includes('异常') || line.includes('报错')
          ? 'error'
          : lower.includes('warn') || line.includes('跳过') || line.includes('警告')
            ? 'warning'
            : 'info'
      return {
        key: `raw-${idx}`,
        ts: '',
        level,
        stage: '',
        message: safeLogText(line),
      }
    })
    .filter(item => item.message)
    .filter((item) => (!onlyWarnErr.value ? true : item.level === 'error' || item.level === 'warning'))
})

async function loadExecDetail() {
  const item = selectedExec.value
  files.value = []
  logs.value = []
  loadingDetail.value = false
  if (!item) return
  if (!isTransfer(item)) {
    await loadActivityReceipt(item)
    return
  }
  loadingDetail.value = true
  try {
    const [fileRows, logRows] = await Promise.all([
      fetchTaskExecutionFiles(item.id, { limit: 200 }).catch(() => []),
      fetchTaskExecutionLogs(item.id, { limit: 300 }).catch(() => []),
    ])
    if (selectedExec.value !== item) return
    files.value = fileRows
    logs.value = logRows
    // 若本次执行没有文件明细（例如跳过/搜源未命中），自动切到「完整步骤日志」一眼看原因
    if (fileRows.length === 0 && (logRows.length > 0 || Boolean(selectedExec.value?.run_log))) {
      detailTab.value = 'logs'
    } else if (fileRows.length > 0) {
      detailTab.value = 'files'
    }
  } finally {
    if (selectedExec.value === item) loadingDetail.value = false
  }
}

let executionRequest = 0
let inFlight = false
async function loadExecutions(options?: { silent?: boolean }) {
  if (inFlight || !props.open || !props.task?.id) return
  inFlight = true
  const request = ++executionRequest
  if (!options?.silent) {
    loadingExecs.value = true
    execError.value = ''
  }
  try {
    const rows = await fetchTaskExecutions(props.task.id, 20)
    if (request !== executionRequest) return
    execError.value = ''
    receipts.value = new Map()
    executions.value = rows
    const targetId =
      selectedExecId.value && rows.some((r) => r.id === selectedExecId.value)
        ? selectedExecId.value
        : (rows[0]?.id ?? null)
    selectedExecId.value = targetId
    await loadExecDetail()
  } catch {
    if (request !== executionRequest) return
    execError.value = '暂时无法加载追剧日志，请稍后刷新。'
  } finally {
    if (request === executionRequest) {
      inFlight = false
      loadingExecs.value = false
    }
  }
}

function handleSelectExec(execId: number) {
  selectedExecId.value = execId
  fileFilter.value = 'all'
  onlyWarnErr.value = false
  void loadExecDetail()
}

async function copyLogs() {
  const text = displayLogLines.value
    .map((x) => [x.ts, x.stage ? `[${x.stage}]` : '', x.message].filter(Boolean).join(' '))
    .join('\n')
  if (!text) return
  const ok = await copyToClipboard(text)
  if (ok) {
    toast.success('日志已复制到剪贴板')
  } else {
    toast.error('复制失败，请手动选中复制')
  }
}

watch(
  [() => props.open, () => props.task?.id],
  ([isOpen, tid]) => {
    ++executionRequest
    inFlight = false
    if (isOpen && tid) {
      executions.value = []
      selectedExecId.value = null
      fileFilter.value = 'all'
      onlyWarnErr.value = false
      void loadExecutions()
    }
  },
  { immediate: true },
)

let pollTimer: ReturnType<typeof setInterval> | undefined
function stopPolling() {
  clearInterval(pollTimer)
  pollTimer = undefined
}

watch(
  () => props.open && isSearchingNow.value && executions.value.length === 0,
  (poll) => {
    if (poll) {
      pollTimer = setInterval(() => void loadExecutions({ silent: true }), 3000)
    } else {
      stopPolling()
    }
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  ++executionRequest
  stopPolling()
})
</script>

<template>
  <BaseModal
      :open="Boolean(open && task)"
      hide-header
      width="max-w-4xl"
      z-class="z-[85]"
      content-class="max-h-[86dvh] min-h-[22rem] md:h-[82dvh]"
      @close="emit('update:open', false)"
    >
      <template v-if="open && task">
        <!-- Header -->
        <div class="flex items-center justify-between gap-3 border-b border-[hsl(var(--border))] px-4 py-3 sm:px-5">
          <div class="min-w-0">
            <div class="flex items-center gap-2">
              <History class="h-4 w-4 shrink-0 text-[hsl(var(--primary))]" />
              <h3 class="truncate text-sm font-semibold text-[hsl(var(--foreground))] sm:text-base">
                追剧执行日志 · {{ task.taskname }}
              </h3>
            </div>
            <p class="mt-0.5 truncate text-xs text-[hsl(var(--muted-foreground))]">
              保存目录：{{ task.savepath || '-' }} · 查看搜源、换链、磁力下载和转存记录
            </p>
          </div>
          <div class="flex shrink-0 items-center gap-1.5">
            <button
              type="button"
              class="inline-flex h-8 items-center gap-1 rounded-lg border border-[hsl(var(--border))] px-2.5 text-xs text-[hsl(var(--foreground))] hover:bg-[hsl(var(--accent))] cursor-pointer"
              :disabled="loadingExecs || loadingDetail"
              @click="loadExecutions()"
            >
              <RefreshCw class="h-3.5 w-3.5" :class="{ 'animate-spin': loadingExecs || loadingDetail }" />
              刷新
            </button>
            <button
              type="button"
              class="inline-flex h-8 w-8 items-center justify-center rounded-lg text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] cursor-pointer"
              aria-label="关闭"
              @click="emit('update:open', false)"
            >
              <X class="h-4 w-4" />
            </button>
          </div>
        </div>

        <!-- Body -->
        <div v-if="loadingExecs && executions.length === 0" class="flex flex-1 items-center justify-center gap-2 text-xs text-[hsl(var(--muted-foreground))]">
          <Loader2 class="h-4 w-4 animate-spin" />
          正在加载执行记录...
        </div>
        <div v-else-if="execError" class="flex flex-1 flex-col items-center justify-center gap-2 p-6 text-center text-xs text-rose-500">
          <AlertCircle class="h-6 w-6" />
          <p>{{ execError }}</p>
        </div>
        <div v-else-if="executions.length === 0" class="flex flex-1 flex-col items-center justify-center gap-2 p-6 text-center text-xs text-[hsl(var(--muted-foreground))]">
          <template v-if="isSearchingNow">
            <Loader2 class="h-6 w-6 animate-spin text-[hsl(var(--primary))]" />
            <p class="font-semibold text-[hsl(var(--foreground))]">正在后台自动搜源中…</p>
            <p>正在匹配可用网盘资源，完成后会自动刷新显示结果。</p>
          </template>
          <template v-else>
            <Clock class="h-6 w-6 opacity-60" />
            <p>暂无追剧记录，搜源或转存后可在这里查看结果。</p>
          </template>
        </div>
        <div v-else class="flex min-h-0 flex-1 flex-col md:flex-row">
          <!-- Left: recent executions timeline -->
          <aside class="flex max-h-40 shrink-0 flex-row gap-1.5 overflow-x-auto border-b border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] p-2.5 md:max-h-none md:w-64 md:flex-col md:overflow-x-hidden md:overflow-y-auto md:border-r md:border-b-0">
            <button
              v-for="ex in executions"
              :key="ex.id"
              type="button"
              class="flex w-52 shrink-0 flex-col gap-1 rounded-xl border px-3 py-2 text-left transition cursor-pointer md:w-full"
              :class="
                selectedExec?.id === ex.id
                  ? 'border-[hsl(var(--primary)/0.6)] bg-[hsl(var(--card))] shadow-xs'
                  : 'border-transparent hover:bg-[hsl(var(--card)/0.7)]'
              "
              @click="handleSelectExec(ex.id)"
            >
              <div class="flex items-center justify-between gap-1.5">
                <span class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[11px] font-medium">
                  {{ eventLabel(ex) }}
                </span>
                <span class="rounded-full px-1.5 py-0.5 text-[10px] font-semibold" :class="statusMeta(ex).cls">
                  {{ statusMeta(ex).label }}
                </span>
              </div>
              <div class="text-[11px] font-medium tabular-nums text-[hsl(var(--foreground))]">
                {{ formatDateTime(ex.started_at) }}
              </div>
              <p class="line-clamp-2 text-[11px] leading-snug text-[hsl(var(--muted-foreground))]">
                {{ eventSummary(ex, receipts.get(ex)) }}
              </p>
            </button>
          </aside>

          <!-- Right: selected execution details -->
          <section v-if="selectedExec" class="flex min-h-0 min-w-0 flex-1 flex-col">
            <!-- Summary banner -->
            <div class="border-b border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.18)] px-4 py-3 text-xs space-y-1.5">
              <div class="flex flex-wrap items-center gap-2">
                <span class="font-semibold">{{ eventLabel(selectedExec) }}</span>
                <span class="rounded-full px-2 py-0.5 text-[11px] font-semibold" :class="statusMeta(selectedExec).cls">
                  {{ statusMeta(selectedExec).label }}
                </span>
                <span class="text-[hsl(var(--muted-foreground))]">
                  {{ formatDateTime(selectedExec.started_at) }}
                </span>
                <span v-if="isTransfer(selectedExec) && selectedExec.finished_at" class="text-[hsl(var(--muted-foreground))]">
                  结束于 {{ formatDateTime(selectedExec.finished_at) }}（耗时 {{ formatDuration(selectedExec.started_at, selectedExec.finished_at) || '不到一秒' }}）
                </span>
              </div>
              <div
                class="rounded-lg px-2.5 py-1.5 text-xs leading-relaxed"
                :class="
                  String(selectedExec.status || '').toLowerCase() === 'failed'
                    ? 'bg-rose-500/10 text-rose-700 dark:text-rose-300'
                    : ['skipped', 'partial'].includes(selectedExec.status)
                      ? 'bg-amber-500/10 text-amber-800 dark:text-amber-200'
                      : 'bg-emerald-500/10 text-emerald-800 dark:text-emerald-200'
                "
              >
                <span class="font-semibold">结果说明：</span>{{ eventSummary(selectedExec, receipt) }}
              </div>
            </div>

            <!-- 转存记录才有文件和步骤明细 -->
            <div v-if="isTransfer(selectedExec)" class="flex flex-wrap items-center justify-between gap-2 border-b border-[hsl(var(--border))] px-4 py-2">
              <div class="inline-flex items-center gap-1 rounded-full bg-[hsl(var(--muted)/0.7)] p-0.5 text-xs">
                <button
                  type="button"
                  class="inline-flex items-center gap-1 rounded-full px-3 py-1 font-medium transition cursor-pointer"
                  :class="detailTab === 'files' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))]'"
                  @click="detailTab = 'files'"
                >
                  <FileVideo class="h-3.5 w-3.5" />
                  转存文件明细
                  <span class="opacity-70">({{ fileStats.total }})</span>
                </button>
                <button
                  type="button"
                  class="inline-flex items-center gap-1 rounded-full px-3 py-1 font-medium transition cursor-pointer"
                  :class="detailTab === 'logs' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))]'"
                  @click="detailTab = 'logs'"
                >
                  <ScrollText class="h-3.5 w-3.5" />
                  完整步骤日志
                  <span class="opacity-70">({{ displayLogLines.length }})</span>
                </button>
              </div>

              <!-- Contextual filters -->
              <div v-if="detailTab === 'files' && files.length > 0" class="flex flex-wrap items-center gap-1 text-[11px]">
                <button
                  v-for="opt in [
                    { k: 'all', label: `全部 ${fileStats.total}` },
                    { k: 'saved', label: `已转存 ${fileStats.saved}` },
                    { k: 'skipped', label: `跳过 ${fileStats.skipped}` },
                    { k: 'failed', label: `失败 ${fileStats.failed}` },
                  ]"
                  :key="opt.k"
                  type="button"
                  class="rounded-full px-2 py-0.5 transition cursor-pointer"
                  :class="fileFilter === opt.k ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]' : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'"
                  @click="fileFilter = opt.k as any"
                >
                  {{ opt.label }}
                </button>
              </div>
              <div v-else-if="detailTab === 'logs'" class="flex items-center gap-2 text-[11px]">
                <label class="inline-flex items-center gap-1.5 cursor-pointer text-[hsl(var(--muted-foreground))]">
                  <input v-model="onlyWarnErr" type="checkbox" class="rounded accent-[hsl(var(--primary))]" />
                  仅看警告/错误
                </label>
                <button
                  type="button"
                  class="inline-flex items-center gap-1 rounded-md border border-[hsl(var(--border))] px-2 py-0.5 text-[hsl(var(--foreground))] hover:bg-[hsl(var(--accent))] cursor-pointer"
                  @click="copyLogs"
                >
                  <Copy class="h-3 w-3" />
                  复制
                </button>
              </div>
            </div>

            <!-- Content area -->
            <div v-if="isTransfer(selectedExec) && loadingDetail" class="flex flex-1 items-center justify-center gap-2 text-xs text-[hsl(var(--muted-foreground))]">
              <Loader2 class="h-4 w-4 animate-spin" />
              正在加载明细...
            </div>
            <div v-else-if="isTransfer(selectedExec) && detailTab === 'files'" class="flex-1 overflow-y-auto p-3 sm:p-4">
              <div v-if="filteredFiles.length === 0" class="flex h-full flex-col items-center justify-center gap-1.5 py-10 text-xs text-[hsl(var(--muted-foreground))]">
                <SkipForward class="h-5 w-5 opacity-60" />
                <p>本次执行无匹配的文件转存记录，可切换到「完整步骤日志」查看具体执行过程与跳过原因。</p>
              </div>
              <div v-else class="space-y-2">
                <div
                  v-for="f in filteredFiles"
                  :key="f.id"
                  class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--background)/0.6)] p-2.5 text-xs"
                >
                  <div class="flex flex-wrap items-center justify-between gap-2">
                    <div class="flex min-w-0 items-center gap-1.5">
                      <CheckCircle2 v-if="['saved', 'success', 'renamed'].includes(String(f.status).toLowerCase())" class="h-3.5 w-3.5 shrink-0 text-emerald-500" />
                      <AlertCircle v-else-if="String(f.status).toLowerCase() === 'failed'" class="h-3.5 w-3.5 shrink-0 text-rose-500" />
                      <SkipForward v-else class="h-3.5 w-3.5 shrink-0 text-slate-400" />
                      <span class="truncate font-medium text-[hsl(var(--foreground))]" :title="f.origin_name">
                        {{ f.origin_name }}
                      </span>
                    </div>
                    <div class="flex shrink-0 items-center gap-1.5">
                      <span v-if="f.file_size > 0" class="text-[11px] tabular-nums text-[hsl(var(--muted-foreground))]">
                        {{ formatBytes(f.file_size) }}
                      </span>
                      <span class="rounded-full px-1.5 py-0.5 text-[10px] font-semibold" :class="fileStatusMeta(f.status).cls">
                        {{ fileStatusMeta(f.status).label }}
                      </span>
                    </div>
                  </div>
                  <div v-if="f.target_name && f.target_name !== f.origin_name" class="mt-1 truncate pl-5 text-[11px] text-emerald-700 dark:text-emerald-300" :title="f.target_name">
                    → 重命名：{{ f.target_name }}
                  </div>
                  <div v-if="f.reason" class="mt-1 pl-5 text-[11px] text-[hsl(var(--muted-foreground))]">
                    原因：{{ f.reason }}
                  </div>
                </div>
              </div>
            </div>
            <div v-else-if="isTransfer(selectedExec)" class="flex-1 overflow-y-auto bg-[hsl(var(--muted)/0.12)] p-3 sm:p-4 font-mono text-[11px] leading-relaxed">
              <div v-if="displayLogLines.length === 0" class="py-10 text-center font-sans text-xs text-[hsl(var(--muted-foreground))]">
                暂无可显示的步骤日志
              </div>
              <div v-else class="space-y-1">
                <div
                  v-for="line in displayLogLines"
                  :key="line.key"
                  class="flex gap-2 rounded px-1.5 py-0.5 hover:bg-[hsl(var(--muted)/0.45)]"
                  :class="
                    line.level === 'error'
                      ? 'bg-rose-500/10 text-rose-700 dark:text-rose-300'
                      : line.level === 'warning' || line.level === 'warn'
                        ? 'bg-amber-500/10 text-amber-800 dark:text-amber-200'
                        : 'text-[hsl(var(--foreground)/0.9)]'
                  "
                >
                  <span v-if="line.ts" class="shrink-0 tabular-nums opacity-60">{{ line.ts }}</span>
                  <span v-if="line.stage" class="shrink-0 rounded bg-[hsl(var(--muted))] px-1 text-[10px] opacity-80">{{ line.stage }}</span>
                  <span class="min-w-0 break-all whitespace-pre-wrap">{{ line.message }}</span>
                </div>
              </div>
            </div>
            <!-- 非转存类追剧活动（自动搜源 / 自动换链 / 磁力兜底）：展示对比明细或摘要，避免大片空白 -->
            <div v-else class="flex-1 overflow-y-auto p-3.5 sm:p-4 space-y-3 text-xs">
              <section v-if="receipt" class="space-y-2">
                <p v-if="receipt.summary" class="font-medium leading-relaxed">{{ receipt.summary }}</p>
                <ol v-if="receipt.rows.length" class="divide-y divide-[hsl(var(--border))] rounded-xl border border-[hsl(var(--border))] px-3">
                  <li v-for="(row, index) in receipt.rows" :key="index" class="space-y-1 py-2">
                    <p class="text-[11px] text-[hsl(var(--muted-foreground))]">{{ row.label }}</p>
                    <p>{{ row.result }}</p>
                  </li>
                </ol>
              </section>
              <div
                v-else-if="activitySnapshot.hasStructured"
                data-testid="auto-search-detail-panel"
                class="space-y-3"
              >
                <div class="flex flex-wrap items-center gap-1.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                  <span
                    v-if="activitySnapshot.keywords.length"
                    class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.45)] px-2 py-0.5 text-[hsl(var(--foreground))]"
                  >
                    搜索词：{{ activitySnapshot.keywords.join(' / ') }}
                  </span>
                  <span
                    v-if="activitySnapshot.fetchedTotal !== null"
                    class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.45)] px-2 py-0.5"
                  >
                    搜到 {{ activitySnapshot.fetchedTotal }} 条候选
                  </span>
                  <span
                    v-if="activitySnapshot.previewCandidates !== null"
                    class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.45)] px-2 py-0.5"
                  >
                    已预览 {{ activitySnapshot.previewCandidates }} 条
                  </span>
                  <span
                    v-if="activitySnapshot.blockedCount !== null && activitySnapshot.blockedCount > 0"
                    class="rounded-lg border border-amber-500/30 bg-amber-500/10 px-2 py-0.5 text-amber-700 dark:text-amber-300"
                  >
                    已拦截 {{ activitySnapshot.blockedCount }} 条不满足条件候选
                  </span>
                </div>

                <div
                  v-if="activitySnapshot.oldSide || activitySnapshot.newSide"
                  class="grid grid-cols-1 gap-2.5 sm:grid-cols-2"
                >
                  <div
                    v-if="activitySnapshot.oldSide"
                    class="rounded-xl border border-emerald-500/25 bg-emerald-500/5 p-3 space-y-1.5"
                  >
                    <div class="flex items-center justify-between gap-2">
                      <span class="font-semibold text-emerald-700 dark:text-emerald-300">当前保留主链</span>
                      <span class="rounded-full bg-emerald-500/15 px-2 py-0.5 text-[10px] font-semibold text-emerald-700 dark:text-emerald-300">
                        {{ formatResolutionLabel(activitySnapshot.oldSide.resolution) }}
                      </span>
                    </div>
                    <div class="flex flex-wrap gap-x-3 gap-y-1 text-[11px] text-[hsl(var(--muted-foreground))]">
                      <span v-if="typeof activitySnapshot.oldSide.files === 'number'">文件数：{{ activitySnapshot.oldSide.files }} 个</span>
                      <span v-if="typeof activitySnapshot.oldSide.bytes === 'number' && activitySnapshot.oldSide.bytes > 0">
                        总大小：{{ formatBytes(activitySnapshot.oldSide.bytes) }}
                      </span>
                      <span v-if="activitySnapshot.oldSide.max_ep">最新集：{{ activitySnapshot.oldSide.max_ep }}</span>
                    </div>
                    <p
                      v-if="activitySnapshot.oldSide.driveName"
                      class="truncate text-[11px] text-[hsl(var(--muted-foreground))]"
                    >
                      {{ activitySnapshot.oldSide.driveName }}
                    </p>
                  </div>

                  <div
                    v-if="activitySnapshot.newSide"
                    class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] p-3 space-y-1.5"
                  >
                    <div class="flex items-center justify-between gap-2">
                      <span class="font-semibold text-[hsl(var(--foreground))]">本次搜到候选</span>
                      <span class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10px] font-semibold text-[hsl(var(--muted-foreground))]">
                        {{ formatResolutionLabel(activitySnapshot.newSide.resolution) }}
                      </span>
                    </div>
                    <div class="flex flex-wrap gap-x-3 gap-y-1 text-[11px] text-[hsl(var(--muted-foreground))]">
                      <span v-if="typeof activitySnapshot.newSide.files === 'number'">文件数：{{ activitySnapshot.newSide.files }} 个</span>
                      <span v-if="typeof activitySnapshot.newSide.bytes === 'number' && activitySnapshot.newSide.bytes > 0">
                        总大小：{{ formatBytes(activitySnapshot.newSide.bytes) }}
                      </span>
                      <span v-if="activitySnapshot.newSide.max_ep">最新集：{{ activitySnapshot.newSide.max_ep }}</span>
                    </div>
                    <p
                      v-if="activitySnapshot.newSide.driveName"
                      class="truncate text-[11px] text-[hsl(var(--muted-foreground))]"
                    >
                      {{ activitySnapshot.newSide.driveName }}
                    </p>
                  </div>
                </div>
              </div>

              <div
                v-if="!receipt && displayLogLines.length > 0"
                class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.18)] p-3 space-y-1 text-[11px] leading-relaxed text-[hsl(var(--foreground)/0.9)]"
              >
                <div class="font-medium text-[hsl(var(--muted-foreground))]">过程记录</div>
                <div v-for="line in displayLogLines" :key="line.key" class="break-words whitespace-pre-wrap">
                  {{ line.message }}
                </div>
              </div>

              <div
                v-else-if="!receipt && !activitySnapshot.hasStructured"
                class="flex flex-col items-center justify-center gap-1.5 rounded-xl border border-dashed border-[hsl(var(--border))] py-8 text-center text-xs text-[hsl(var(--muted-foreground))]"
              >
                <Clock class="h-5 w-5 opacity-60" />
                <p>本次{{ eventLabel(selectedExec) }}仅记录了上方摘要，无额外文件变动。</p>
              </div>
            </div>
          </section>
        </div>
      </template>
    </BaseModal>
</template>
