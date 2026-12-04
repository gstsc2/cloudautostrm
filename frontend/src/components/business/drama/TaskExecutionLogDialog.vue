<script setup lang="ts">
import { computed, ref, watch } from 'vue'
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
import type { TaskExecutionItem, TaskItem } from '@/types/tasks'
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

function statusMeta(st?: string | null) {
  const key = String(st || '').toLowerCase()
  return STATUS_META[key] || { label: st || '未知', cls: 'bg-slate-500/15 text-slate-600 dark:text-slate-300' }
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
  if (sec < 60) return `${sec}s`
  const m = Math.floor(sec / 60)
  const r = sec % 60
  return r > 0 ? `${m}m${r}s` : `${m}m`
}

const selectedExec = computed(() =>
  executions.value.find((x) => x.id === selectedExecId.value) || executions.value[0] || null,
)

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
        stage: entry.stage || '',
        message: entry.message,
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
        message: line,
      }
    })
    .filter((item) => (!onlyWarnErr.value ? true : item.level === 'error' || item.level === 'warning'))
})

async function loadExecDetail(execId: number) {
  loadingDetail.value = true
  try {
    const [fileRows, logRows] = await Promise.all([
      fetchTaskExecutionFiles(execId, { limit: 200 }).catch(() => []),
      fetchTaskExecutionLogs(execId, { limit: 300 }).catch(() => []),
    ])
    files.value = fileRows
    logs.value = logRows
    // 若本次执行没有文件明细（例如跳过/搜源未命中），自动切到「完整步骤日志」一眼看原因
    if (fileRows.length === 0 && (logRows.length > 0 || Boolean(selectedExec.value?.run_log))) {
      detailTab.value = 'logs'
    } else if (fileRows.length > 0) {
      detailTab.value = 'files'
    }
  } finally {
    loadingDetail.value = false
  }
}

async function loadExecutions() {
  if (!props.task?.id) return
  loadingExecs.value = true
  execError.value = ''
  try {
    const rows = await fetchTaskExecutions(props.task.id, 20)
    executions.value = rows
    const targetId =
      selectedExecId.value && rows.some((r) => r.id === selectedExecId.value)
        ? selectedExecId.value
        : (rows[0]?.id ?? null)
    selectedExecId.value = targetId
    if (targetId != null) {
      await loadExecDetail(targetId)
    } else {
      files.value = []
      logs.value = []
    }
  } catch (e: any) {
    execError.value = e?.response?.data?.message || e?.message || '加载追剧执行日志失败'
  } finally {
    loadingExecs.value = false
  }
}

function handleSelectExec(execId: number) {
  selectedExecId.value = execId
  fileFilter.value = 'all'
  onlyWarnErr.value = false
  void loadExecDetail(execId)
}

async function copyLogs() {
  const text = displayLogLines.value
    .map((x) => [x.ts, x.stage ? `[${x.stage}]` : '', x.message].filter(Boolean).join(' '))
    .join('\n')
  if (!text) return
  try {
    await navigator.clipboard.writeText(text)
    toast.success('日志已复制到剪贴板')
  } catch {
    toast.error('复制失败，请手动选中复制')
  }
}

watch(
  () => [props.open, props.task?.id] as const,
  ([isOpen, tid]) => {
    if (isOpen && tid) {
      selectedExecId.value = null
      fileFilter.value = 'all'
      onlyWarnErr.value = false
      void loadExecutions()
    }
  },
  { immediate: true },
)
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open && task"
      class="fixed inset-0 z-50 flex items-center justify-center bg-black/55 p-3 sm:p-5 backdrop-blur-[2px]"
      @click.self="emit('update:open', false)"
    >
      <div class="flex h-[86vh] w-full max-w-4xl flex-col overflow-hidden rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] shadow-2xl">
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
              保存目录：{{ task.savepath || '-' }} · 查看近期执行状态、转存文件明细以及跳过/失败原因
            </p>
          </div>
          <div class="flex shrink-0 items-center gap-1.5">
            <button
              type="button"
              class="inline-flex h-8 items-center gap-1 rounded-lg border border-[hsl(var(--border))] px-2.5 text-xs text-[hsl(var(--foreground))] hover:bg-[hsl(var(--accent))] cursor-pointer"
              :disabled="loadingExecs || loadingDetail"
              @click="loadExecutions"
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
          <Clock class="h-6 w-6 opacity-60" />
          <p>该追剧任务尚未执行过，点击卡片上的「运行」后即可在此查看详细进度与日志。</p>
        </div>
        <div v-else class="flex min-h-0 flex-1 flex-col md:flex-row">
          <!-- Left: recent executions timeline -->
          <aside class="flex max-h-40 shrink-0 flex-row gap-1.5 overflow-x-auto border-b border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] p-2.5 md:max-h-none md:w-64 md:flex-col md:overflow-x-hidden md:overflow-y-auto md:border-r md:border-b-0">
            <button
              v-for="ex in executions"
              :key="ex.id"
              type="button"
              class="flex min-w-[175px] shrink-0 flex-col gap-1 rounded-xl border px-3 py-2 text-left transition cursor-pointer md:min-w-0"
              :class="
                selectedExec?.id === ex.id
                  ? 'border-[hsl(var(--primary)/0.6)] bg-[hsl(var(--card))] shadow-xs'
                  : 'border-transparent hover:bg-[hsl(var(--card)/0.7)]'
              "
              @click="handleSelectExec(ex.id)"
            >
              <div class="flex items-center justify-between gap-1.5">
                <span class="rounded-full px-1.5 py-0.5 text-[10px] font-semibold" :class="statusMeta(ex.status).cls">
                  {{ statusMeta(ex.status).label }}
                </span>
                <span class="text-[11px] tabular-nums text-[hsl(var(--muted-foreground))]">
                  {{ formatDuration(ex.started_at, ex.finished_at) || '-' }}
                </span>
              </div>
              <div class="text-[11px] font-medium tabular-nums text-[hsl(var(--foreground))]">
                {{ formatDateTime(ex.started_at) }}
              </div>
              <p v-if="ex.message" class="line-clamp-2 text-[11px] leading-snug text-[hsl(var(--muted-foreground))]">
                {{ ex.message }}
              </p>
            </button>
          </aside>

          <!-- Right: selected execution details -->
          <section v-if="selectedExec" class="flex min-h-0 min-w-0 flex-1 flex-col">
            <!-- Summary banner -->
            <div class="border-b border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.18)] px-4 py-3 text-xs space-y-1.5">
              <div class="flex flex-wrap items-center gap-2">
                <span class="rounded-full px-2 py-0.5 text-[11px] font-semibold" :class="statusMeta(selectedExec.status).cls">
                  {{ statusMeta(selectedExec.status).label }}
                </span>
                <span class="text-[hsl(var(--muted-foreground))]">
                  开始：{{ formatDateTime(selectedExec.started_at) }}
                </span>
                <span v-if="selectedExec.finished_at" class="text-[hsl(var(--muted-foreground))]">
                  结束：{{ formatDateTime(selectedExec.finished_at) }}（耗时 {{ formatDuration(selectedExec.started_at, selectedExec.finished_at) || '<1s' }}）
                </span>
                <span v-if="selectedExec.stage" class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 font-mono text-[10px] text-[hsl(var(--muted-foreground))]">
                  阶段：{{ selectedExec.stage }}
                </span>
              </div>
              <div
                v-if="selectedExec.message"
                class="rounded-lg px-2.5 py-1.5 text-xs leading-relaxed"
                :class="
                  String(selectedExec.status || '').toLowerCase() === 'failed'
                    ? 'bg-rose-500/10 text-rose-700 dark:text-rose-300'
                    : String(selectedExec.status || '').toLowerCase() === 'skipped'
                      ? 'bg-amber-500/10 text-amber-800 dark:text-amber-200'
                      : 'bg-emerald-500/10 text-emerald-800 dark:text-emerald-200'
                "
              >
                <span class="font-semibold">结果说明：</span>{{ selectedExec.message }}
              </div>
            </div>

            <!-- Tabs bar -->
            <div class="flex flex-wrap items-center justify-between gap-2 border-b border-[hsl(var(--border))] px-4 py-2">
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
            <div v-if="loadingDetail" class="flex flex-1 items-center justify-center gap-2 text-xs text-[hsl(var(--muted-foreground))]">
              <Loader2 class="h-4 w-4 animate-spin" />
              正在加载明细...
            </div>
            <div v-else-if="detailTab === 'files'" class="flex-1 overflow-y-auto p-3 sm:p-4">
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
            <div v-else class="flex-1 overflow-y-auto bg-[hsl(var(--muted)/0.12)] p-3 sm:p-4 font-mono text-[11px] leading-relaxed">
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
          </section>
        </div>
      </div>
    </div>
  </Teleport>
</template>
