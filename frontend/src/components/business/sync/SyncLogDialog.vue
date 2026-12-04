<script setup lang="ts">
import { ref, reactive, watch, nextTick, onBeforeUnmount, computed } from 'vue'
import SyncFileRow from '@/components/business/sync/SyncFileRow.vue'
import { useStreamLog } from '@/composables/useStreamLog'
import { fetchSyncExecutionLatest, fetchSyncExecutionFiles, fetchSyncExecutions, cancelSyncExecution } from '@/api/syncTasks'
import type { SyncExecutionItem } from '@/types/syncTasks'
import { useToast } from '@/composables/useToast'
import { parseServerDate } from '@/lib/datetime'

interface Props {
  visible: boolean
  url: string
  title?: string
  method?: 'GET' | 'POST'
  taskId?: number | null
  initialExecutionId?: number | null
}

const props = withDefaults(defineProps<Props>(), {
  title: '执行日志',
  method: 'POST',
  taskId: null,
  initialExecutionId: null,
})

const emit = defineEmits<{
  'update:visible': [val: boolean]
  done: []
  'retry-failed': [executionId: number]
}>()

const { toast } = useToast()

// --- State ---
const status = ref<'idle' | 'connecting' | 'running' | 'done' | 'error'>('idle')
const stats = reactive({
  total: 0,
  done: 0,
  copied: 0,
  deleted: 0,
  skipped: 0,
  failed: 0,
  totalBytes: 0,
  doneBytes: 0,
  sourceDeleted: 0,
})
const startedAt = ref<string | null>(null)
const finishedAt = ref<string | null>(null)
const nowTick = ref<number>(Date.now())
let elapsedTimer: ReturnType<typeof setInterval> | null = null

function startElapsedTicker() {
  if (elapsedTimer) return
  nowTick.value = Date.now()
  elapsedTimer = setInterval(() => {
    nowTick.value = Date.now()
  }, 1000)
}

function stopElapsedTicker() {
  if (elapsedTimer) {
    clearInterval(elapsedTimer)
    elapsedTimer = null
  }
}
const fileEventsMap = ref(new Map<string, { ts: string; action: string; status: string; path: string; size: number | null; message: string | null }>())
const rawLogs = ref<string[]>([])
// 浏览器侧日志行数上限，超出后丢弃最早的行，避免长任务拖垮 DOM/内存
const MAX_RAW_LOG_LINES = 5000
const trimmedLogLines = ref(0)
const stage = ref('')
const resultMessage = ref('')
const activeTab = ref<'files' | 'logs'>('files')

const logContainerRef = ref<HTMLDivElement | null>(null)
const fileContainerRef = ref<HTMLDivElement | null>(null)

// --- SSE ---
const { start, stop, isConnected } = useStreamLog({
  url: computed(() => props.url),
  method: computed(() => props.method),
  onMessage(data: any) {
    const type = data.type || 'log'
    switch (type) {
      case 'init':
        status.value = 'running'
        // 记录当前执行ID，用于轮询时验证
        if (data.execution_id) {
          setCurrentExecutionId(data.execution_id)
          // 新执行开始，清空旧文件数据
          fileEventsMap.value.clear()
          fileEventsMap.value = new Map()
          stats.total = 0
          stats.done = 0
          stats.copied = 0
          stats.deleted = 0
          stats.skipped = 0
          stats.failed = 0
          stats.totalBytes = 0
          stats.doneBytes = 0
          stats.sourceDeleted = 0
          startedAt.value = new Date().toISOString()
          finishedAt.value = null
          startElapsedTicker()
        }
        break
      case 'log':
        rawLogs.value.push(data.line || data.message || '')
        if (rawLogs.value.length > MAX_RAW_LOG_LINES) {
          const overflow = rawLogs.value.length - MAX_RAW_LOG_LINES
          rawLogs.value.splice(0, overflow)
          trimmedLogLines.value += overflow
        }
        nextTick(() => scrollLogsToBottom())
        break
      case 'stage':
        stage.value = data.stage || ''
        break
      case 'progress':
        stats.total = data.total_files ?? stats.total
        stats.done = data.done_files ?? stats.done
        stats.copied = data.copied_files ?? stats.copied
        stats.deleted = data.deleted_files ?? stats.deleted
        stats.skipped = data.skipped_files ?? stats.skipped
        stats.failed = data.failed_files ?? stats.failed
        if (data.total_bytes != null) stats.totalBytes = Number(data.total_bytes) || 0
        if (data.done_bytes != null) stats.doneBytes = Math.max(stats.doneBytes, Number(data.done_bytes) || 0)
        if (data.source_deleted_files != null) stats.sourceDeleted = Number(data.source_deleted_files) || 0
        if (data.event && data.event.path) {
          const key = data.event.path
          const existing = fileEventsMap.value.get(key)
          const terminalStatuses = ['success', 'done', 'failed', 'skipped', 'aborted']
          // 如果文件已经是终态（来自轮询/数据库的权威数据），不允许 SSE 将其回退到非终态
          const incomingStatus = data.event.status || 'syncing'
          if (existing && terminalStatuses.includes(existing.status) && !terminalStatuses.includes(incomingStatus)) {
            // 跳过此次更新，保留终态
            break
          }
          const merged = {
            ...(existing || {}),
            ...data.event,
            size: data.event.size ?? existing?.size ?? null,
            message: data.event.message ?? existing?.message ?? null,
          }
          fileEventsMap.value.set(key, merged)
          fileEventsMap.value = new Map(fileEventsMap.value)
          nextTick(() => scrollFilesToBottom())
        }
        break
      case 'done':
        status.value = data.status === 'failed' ? 'error' : 'done'
        resultMessage.value = data.message || ''
        if (!finishedAt.value) finishedAt.value = new Date().toISOString()
        stopElapsedTicker()
        // 将所有仍为 syncing 的文件标记为完成（done了但文件没单独报错说明成功了）
        if (data.status !== 'failed') {
          for (const [key, ev] of fileEventsMap.value) {
            if (ev.status === 'syncing' || ev.status === 'SYNC') {
              fileEventsMap.value.set(key, { ...ev, status: 'success' })
            }
          }
          fileEventsMap.value = new Map(fileEventsMap.value)
        }
        break
      case 'error':
        status.value = 'error'
        resultMessage.value = data.message || '发生错误'
        break
    }
  },
  onDone() {
    if (status.value !== 'error') {
      status.value = 'done'
    }
    emit('done')
  },
  onError(err: Error) {
    status.value = 'error'
    rawLogs.value.push(`[ERROR] ${err.message}`)
  },
})

// --- Helpers ---
function scrollLogsToBottom() {
  const el = logContainerRef.value
  if (el) el.scrollTop = el.scrollHeight
}

function scrollFilesToBottom() {
  const el = fileContainerRef.value
  if (el) el.scrollTop = el.scrollHeight
}

function startConnection() {
  status.value = 'connecting'
  rawLogs.value = []
  trimmedLogLines.value = 0
  fileEventsMap.value = new Map()
  stats.total = 0
  stats.done = 0
  stats.copied = 0
  stats.deleted = 0
  stats.skipped = 0
  stats.failed = 0
  stats.totalBytes = 0
  stats.doneBytes = 0
  stats.sourceDeleted = 0
  startedAt.value = null
  finishedAt.value = null
  stage.value = ''
  resultMessage.value = ''
  setCurrentExecutionId(0)
  startElapsedTicker()
  start()
}

function close() {
  emit('update:visible', false)
}

async function handleStop() {
  try {
    const match = props.url.match(/sync-tasks\/(\d+)/)
    if (match) {
      const taskId = Number(match[1])
      const exec = await fetchSyncExecutionLatest(taskId)
      if (exec && exec.status === 'running') {
        await cancelSyncExecution(taskId, exec.id)
      }
    }
  } catch {}
  stop()
  status.value = 'done'
  emit('done')
}

// --- File table sort, filter & pagination + 历史报告切换 ---
const fileSortBy = ref<'ts' | 'status'>('ts')
const fileSortOrder = ref<'desc' | 'asc'>('desc')
const fileStatusFilter = ref<'all' | 'failed' | 'success' | 'skipped'>('all')
const filePage = ref(1)
const filePageSize = ref(50)

const historyList = ref<SyncExecutionItem[]>([])
const selectedHistoryId = ref<number | null>(null)
const viewingHistory = ref(false)
const activeExecutionIdRef = ref<number>(0)

const failedFileEvents = computed(() =>
  [...fileEventsMap.value.values()].filter((ev) => String(ev.status || '').toLowerCase() === 'failed'),
)

const filteredFileEvents = computed(() => {
  const all = [...fileEventsMap.value.values()]
  if (fileStatusFilter.value === 'all') return all
  if (fileStatusFilter.value === 'failed') {
    return all.filter((ev) => String(ev.status || '').toLowerCase() === 'failed')
  }
  if (fileStatusFilter.value === 'success') {
    return all.filter((ev) => ['success', 'done', 'copied'].includes(String(ev.status || '').toLowerCase()))
  }
  return all.filter((ev) => String(ev.status || '').toLowerCase() === 'skipped')
})

const sortedFileEvents = computed(() => {
  const items = [...filteredFileEvents.value]
  if (fileSortBy.value === 'ts') {
    items.sort((a, b) => fileSortOrder.value === 'desc'
      ? (b.ts || '').localeCompare(a.ts || '')
      : (a.ts || '').localeCompare(b.ts || ''))
  } else if (fileSortBy.value === 'status') {
    const order: Record<string, number> = { failed: 0, syncing: 1, pending: 2, success: 3, done: 3, skipped: 4, aborted: 5 }
    items.sort((a, b) => (order[a.status] ?? 9) - (order[b.status] ?? 9))
  }
  return items
})

function formatExecOptionLabel(ex: SyncExecutionItem): string {
  const d = parseServerDate(ex.started_at)
  const ts = d ? d.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false }) : ex.started_at
  const stMap: Record<string, string> = { running: '运行中', success: '成功', failed: '部分失败', cancelled: '已取消' }
  const failedCnt = Number(ex.stats?.failed_files || 0)
  return `#${ex.id} · ${ts} · ${stMap[ex.status] || ex.status}${failedCnt > 0 ? ` (失败 ${failedCnt})` : ''}`
}

async function loadHistoryList() {
  const tid = resolveTaskId()
  if (!tid) return
  try {
    historyList.value = await fetchSyncExecutions(tid)
  } catch {
    historyList.value = []
  }
}

async function loadHistoryExecution(execId: number) {
  const tid = resolveTaskId()
  if (!tid) return
  stop()
  stopPolling()
  viewingHistory.value = true
  selectedHistoryId.value = execId
  setCurrentExecutionId(execId)
  const found = historyList.value.find((x) => x.id === execId)
  const st = found?.stats || {}
  stats.total = Number(st.total_files || 0)
  stats.done = Number(st.done_files || 0)
  stats.copied = Number(st.copied_files || 0)
  stats.deleted = Number(st.deleted_files || 0)
  stats.skipped = Number(st.skipped_files || 0)
  stats.failed = Number(st.failed_files || 0)
  stats.totalBytes = Number(st.total_bytes || 0)
  stats.doneBytes = Number(st.done_bytes || 0)
  stats.sourceDeleted = Number(st.source_deleted_files || 0)
  startedAt.value = found?.started_at || null
  finishedAt.value = found?.finished_at || null
  if (found?.status === 'running') startElapsedTicker()
  else stopElapsedTicker()
  stage.value = found?.stage || ''
  resultMessage.value = found?.message || ''
  status.value = found?.status === 'failed' ? 'error' : found?.status === 'running' ? 'running' : 'done'
  rawLogs.value = found?.run_log ? String(found.run_log).split('\n') : []
  fileEventsMap.value = new Map()
  filePage.value = 1
  try {
    const pageData = await fetchSyncExecutionFiles(tid, execId, { limit: 1000, offset: 0 })
    const nextMap = new Map<string, any>()
    for (const f of pageData.items || []) {
      nextMap.set(f.path, {
        ts: f.updated_at || f.created_at || '',
        action: f.action,
        status: f.status,
        path: f.path,
        size: f.size ?? null,
        message: f.message ?? null,
      })
    }
    fileEventsMap.value = nextMap
  } catch {
    toast.error('加载历史执行文件明细失败')
  }
}

function handleHistoryChange(ev: Event) {
  const raw = (ev.target as HTMLSelectElement).value
  if (!raw || raw === '__LIVE__') {
    viewingHistory.value = false
    selectedHistoryId.value = null
    startConnection()
    startPolling()
    return
  }
  const id = Number(raw)
  if (Number.isFinite(id) && id > 0) {
    loadHistoryExecution(id)
  }
}

async function copyFailedList() {
  const lines = failedFileEvents.value.map((f) => `${f.path}\t${f.message || '未知原因'}`)
  if (!lines.length) return
  try {
    await navigator.clipboard.writeText(lines.join('\n'))
    toast.success(`已复制 ${lines.length} 条失败文件与原因`)
  } catch {
    toast.error('复制失败，请手动查看失败列表')
  }
}

async function copyRawLogs() {
  if (!rawLogs.value.length) return
  try {
    await navigator.clipboard.writeText(rawLogs.value.join('\n'))
    toast.success(`已复制 ${rawLogs.value.length} 行执行日志`)
  } catch {
    toast.error('复制失败')
  }
}

function handleRetryFailedClick() {
  const execId = selectedHistoryId.value || activeExecutionIdRef.value || currentExecutionId
  if (!execId) return
  emit('retry-failed', execId)
}

const fileTotalPages = computed(() => Math.max(1, Math.ceil(sortedFileEvents.value.length / filePageSize.value)))
const filePageItems = computed(() => {
  const start = (filePage.value - 1) * filePageSize.value
  return sortedFileEvents.value.slice(start, start + filePageSize.value)
})

function toggleSort(col: 'ts' | 'status') {
  if (fileSortBy.value === col) {
    fileSortOrder.value = fileSortOrder.value === 'desc' ? 'asc' : 'desc'
  } else {
    fileSortBy.value = col
    fileSortOrder.value = 'desc'
  }
  filePage.value = 1
}

const progressPercent = computed(() => {
  if (stats.total === 0) return 0
  return Math.round((stats.done / stats.total) * 100)
})

function formatBytes(bytes: number): string {
  const n = Number(bytes) || 0
  if (n <= 0) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let v = n
  let idx = 0
  while (v >= 1024 && idx < units.length - 1) {
    v /= 1024
    idx += 1
  }
  return `${v >= 100 || idx === 0 ? v.toFixed(0) : v >= 10 ? v.toFixed(1) : v.toFixed(2)} ${units[idx]}`
}

const effectiveDoneBytes = computed(() => {
  if (stats.doneBytes > 0) return stats.doneBytes
  let sum = 0
  for (const ev of fileEventsMap.value.values()) {
    const st = String(ev.status || '').toLowerCase()
    if (['success', 'done', 'copied'].includes(st) && ev.size && ev.size > 0) {
      sum += Number(ev.size)
    }
  }
  return sum
})

const effectiveTotalBytes = computed(() => {
  if (stats.totalBytes > 0) return stats.totalBytes
  let sum = 0
  for (const ev of fileEventsMap.value.values()) {
    if (ev.size && ev.size > 0) sum += Number(ev.size)
  }
  return sum
})

const elapsedSeconds = computed(() => {
  if (!startedAt.value) return 0
  const s = parseServerDate(startedAt.value)
  if (!s) return 0
  const endMs = finishedAt.value ? (parseServerDate(finishedAt.value)?.getTime() ?? nowTick.value) : nowTick.value
  return Math.max(0, (endMs - s.getTime()) / 1000)
})

const durationText = computed(() => {
  if (!startedAt.value) return '—'
  const secs = Math.floor(elapsedSeconds.value)
  if (secs < 1) return '<1s'
  if (secs < 60) return `${secs}s`
  const mins = Math.floor(secs / 60)
  const rem = secs % 60
  if (mins < 60) return `${mins}m ${rem}s`
  const hrs = Math.floor(mins / 60)
  return `${hrs}h ${mins % 60}m ${rem}s`
})

const throughputText = computed(() => {
  if (effectiveDoneBytes.value <= 0 || elapsedSeconds.value < 0.5) return '—'
  const bps = effectiveDoneBytes.value / elapsedSeconds.value
  return `${formatBytes(bps)}/s`
})

const failureReasonSummary = computed(() => {
  const counts = new Map<string, number>()
  for (const ev of failedFileEvents.value) {
    const raw = String(ev.message || '未知原因').trim().replace(/\s+/g, ' ')
    const key = raw.length > 48 ? `${raw.slice(0, 48)}…` : raw
    counts.set(key, (counts.get(key) || 0) + 1)
  }
  return [...counts.entries()]
    .sort((a, b) => b[1] - a[1])
    .slice(0, 3)
    .map(([reason, count]) => ({ reason, count }))
})

const statusBadgeLabel = computed(() => {
  switch (status.value) {
    case 'idle': return '等待中'
    case 'connecting': return '连接中'
    case 'running': return stage.value === 'aborting' ? '停止中' : stage.value === 'finalizing' ? '收尾中' : '执行中'
    case 'done': return '已完成'
    case 'error': return '失败'
    default: return ''
  }
})

const statusBadgeClass = computed(() => {
  switch (status.value) {
    case 'connecting':
    case 'running':
      return 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]'
    case 'done':
      return 'bg-emerald-500 text-white'
    case 'error':
      return 'bg-[hsl(var(--destructive))] text-[hsl(var(--destructive-foreground))]'
    default:
      return 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'
  }
})

// --- Polling Logic (REST API for file details) ---
let pollTimer: ReturnType<typeof setTimeout> | null = null
let pollInFlight = false
let pollDelayMs = 3000
let currentExecutionId = 0

function setCurrentExecutionId(id: number) {
  currentExecutionId = id
  activeExecutionIdRef.value = id
}

function resolveTaskId(): number | null {
  if (props.taskId) return props.taskId
  const match = props.url.match(/sync-tasks\/(\d+)/)
  return match ? Number(match[1]) : null
}

function startPolling() {
  if (pollTimer) return
  scheduleNextPoll(0) // 立即执行第一次
}

function stopPolling() {
  if (pollTimer) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
}

function scheduleNextPoll(delayMs: number) {
  stopPolling()
  pollTimer = setTimeout(async () => {
    if (pollInFlight) {
      // 上一次还没完成，延迟重试
      scheduleNextPoll(5000)
      return
    }
    pollInFlight = true
    const startTime = Date.now()

    try {
      await pollOnce()
    } finally {
      pollInFlight = false
      const elapsed = Date.now() - startTime

      // 自适应退避
      let nextDelay = 3000
      if (elapsed > 2500) nextDelay = 8000
      else if (elapsed > 1500) nextDelay = 5000
      else if (elapsed > 800) nextDelay = 5000
      else nextDelay = 3000

      pollDelayMs = nextDelay

      // 如果还在运行中，安排下一次
      if (status.value === 'running' || status.value === 'connecting') {
        scheduleNextPoll(pollDelayMs)
      }
    }
  }, delayMs)
}

async function pollOnce() {
  const taskId = resolveTaskId()
  if (!taskId) return
  try {
    const exe = await fetchSyncExecutionLatest(taskId, { max_log_chars: 200 })
    if (!exe) return

    const exeId = exe.id || 0

    // 如果 SSE 已经告知了当前 execution_id，只处理匹配的执行记录
    if (currentExecutionId > 0 && exeId > 0 && exeId !== currentExecutionId) {
      // latest 返回的不是当前正在运行的执行
      if (exeId > currentExecutionId) {
        // 是更新的执行（理论上不应发生），更新追踪
        setCurrentExecutionId(exeId)
      } else {
        // 是旧的已完成执行，忽略其文件数据
        return
      }
    }

    // 如果还没有 currentExecutionId（SSE 还没收到 init），谨慎处理
    if (currentExecutionId === 0 && exeId > 0) {
      if (exe.status === 'running') {
        // 确实是正在运行的执行，可以锁定
        setCurrentExecutionId(exeId)
      } else if (isConnected.value || status.value === 'connecting' || status.value === 'running') {
        // SSE 正在连接或已连接但还没收到 init，而 latest 返回的是已完成的旧执行
        // 新执行可能还没持久化到数据库，忽略此次轮询结果
        return
      } else {
        // 非实时模式（纯轮询查看历史），可以采用
        setCurrentExecutionId(exeId)
      }
    }

    // Update stats from backend
    const s = exe.stats || {}
    stats.total = s.total_files ?? stats.total
    const doneFiles = (s.copied_files ?? 0) + (s.deleted_files ?? 0) + (s.skipped_files ?? 0) + (s.failed_files ?? 0)
    stats.done = s.done_files ?? doneFiles
    stats.copied = s.copied_files ?? stats.copied
    stats.deleted = s.deleted_files ?? stats.deleted
    stats.skipped = s.skipped_files ?? stats.skipped
    stats.failed = s.failed_files ?? stats.failed
    if (s.total_bytes != null) stats.totalBytes = Number(s.total_bytes) || 0
    if (s.done_bytes != null) stats.doneBytes = Math.max(stats.doneBytes, Number(s.done_bytes) || 0)
    if (s.source_deleted_files != null) stats.sourceDeleted = Number(s.source_deleted_files) || 0
    if (exe.started_at) startedAt.value = exe.started_at
    if (exe.finished_at) {
      finishedAt.value = exe.finished_at
      stopElapsedTicker()
    } else if (exe.status === 'running') {
      finishedAt.value = null
      startElapsedTicker()
    }

    // Fetch file details - 只有确认是当前执行时才拉取文件
    if (currentExecutionId > 0 && exeId === currentExecutionId) {
      const filesData = await fetchSyncExecutionFiles(taskId, currentExecutionId, { offset: 0, limit: 500 })
      if (filesData && Array.isArray(filesData.items)) {
        for (const f of filesData.items) {
          if (f.path) {
            fileEventsMap.value.set(f.path, {
              path: f.path,
              status: f.status || 'syncing',
              action: f.action || 'copy',
              size: f.size ?? null,
              message: f.message || null,
              ts: f.updated_at || '',
            })
          }
        }
        fileEventsMap.value = new Map(fileEventsMap.value)
      }
    }

    // Check if execution finished
    if (exe.status && exe.status !== 'running') {
      if (!isConnected.value) {
        // SSE 已断开，轮询是唯一数据源，可以设置终态
        stopPolling()
        if (status.value === 'running' || status.value === 'connecting') {
          status.value = exe.status === 'failed' ? 'error' : 'done'
          resultMessage.value = exe.message || ''
        }
      }
      // else: SSE 仍在连接中，让 SSE 的 done 事件来设置终态，轮询继续保持以同步文件明细
    }
  } catch (e) {
    console.warn('[SyncLogDialog] poll failed:', e)
  }
}

// --- Lifecycle ---
watch(
  () => [props.visible, props.url, props.initialExecutionId] as const,
  async ([val, _url, initExecId]) => {
    if (val) {
      fileStatusFilter.value = 'all'
      await loadHistoryList()
      if (initExecId && initExecId > 0) {
        await loadHistoryExecution(initExecId)
      } else {
        viewingHistory.value = false
        selectedHistoryId.value = null
        startConnection()
        startPolling()
      }
      document.body.style.overflow = 'hidden'
    } else {
      stop()
      stopPolling()
      stopElapsedTicker()
      document.body.style.overflow = ''
    }
  },
)

onBeforeUnmount(() => {
  stop()
  stopPolling()
  stopElapsedTicker()
  document.body.style.overflow = ''
})
</script>

<template>
  <Teleport to="body">
    <Transition name="sync-log-dialog">
      <div
        v-if="visible"
        class="fixed inset-0 z-[100] flex items-center justify-center"
      >
        <!-- Overlay -->
        <div class="absolute inset-0 bg-black/65 backdrop-blur-sm" @click="close" />

        <!-- Panel -->
        <div class="relative z-10 flex h-[85vh] w-[92vw] max-w-5xl flex-col overflow-hidden rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] shadow-2xl">
          <!-- Header -->
          <div class="flex flex-wrap items-center justify-between gap-2 border-b border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.22)] px-5 py-3.5">
            <div class="flex flex-wrap items-center gap-2.5">
              <h2 class="text-base font-semibold tracking-tight text-[hsl(var(--card-foreground))]">
                {{ title }}
              </h2>
              <span
                class="inline-flex items-center rounded-full px-2.5 py-0.5 text-xs font-medium shadow-xs"
                :class="statusBadgeClass"
              >
                {{ statusBadgeLabel }}
              </span>
              <select
                v-if="historyList.length > 0"
                :value="viewingHistory && selectedHistoryId ? String(selectedHistoryId) : '__LIVE__'"
                class="h-7 max-w-[260px] rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 text-xs text-[hsl(var(--foreground))]"
                title="切换查看历史运行报告"
                @change="handleHistoryChange"
              >
                <option value="__LIVE__">当前 / 最新实时报告</option>
                <option v-for="ex in historyList" :key="ex.id" :value="String(ex.id)">
                  {{ formatExecOptionLabel(ex) }}
                </option>
              </select>
            </div>
            <button
              class="flex h-8 w-8 items-center justify-center rounded-lg text-[hsl(var(--muted-foreground))] transition-colors hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))] cursor-pointer"
              @click="close"
            >
              <svg xmlns="http://www.w3.org/2000/svg" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                <line x1="18" y1="6" x2="6" y2="18" />
                <line x1="6" y1="6" x2="18" y2="18" />
              </svg>
            </button>
          </div>

          <!-- Stats Cards -->
          <div class="grid grid-cols-2 gap-2.5 px-5 pt-3.5 pb-2.5 sm:grid-cols-4">
            <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.3)] px-3 py-2.5 text-center">
              <div class="font-mono text-xl font-bold text-[hsl(var(--foreground))]">{{ stats.total }}</div>
              <div class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">总文件</div>
            </div>
            <div class="rounded-xl border border-emerald-500/25 bg-emerald-500/[0.08] px-3 py-2.5 text-center">
              <div class="font-mono text-xl font-bold text-emerald-500">{{ stats.copied + stats.deleted }}</div>
              <div class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">已同步</div>
            </div>
            <div class="rounded-xl border border-amber-500/25 bg-amber-500/[0.08] px-3 py-2.5 text-center">
              <div class="font-mono text-xl font-bold text-amber-500">{{ stats.skipped }}</div>
              <div class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">已跳过</div>
            </div>
            <div class="rounded-xl border border-rose-500/25 bg-rose-500/[0.08] px-3 py-2.5 text-center">
              <div class="font-mono text-xl font-bold text-rose-500">{{ stats.failed }}</div>
              <div class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">失败</div>
            </div>
          </div>

          <!-- Progress Bar -->
          <div class="flex items-center gap-3 px-5 pb-2.5">
            <div class="h-2.5 flex-1 overflow-hidden rounded-full bg-[hsl(var(--muted))] ring-1 ring-inset ring-[hsl(var(--border)/0.6)]">
              <div
                class="h-full rounded-full transition-all duration-300"
                :class="stats.failed > 0 ? 'bg-gradient-to-r from-amber-500 to-rose-500' : 'bg-gradient-to-r from-[hsl(var(--primary))] to-emerald-500'"
                :style="{ width: `${progressPercent}%` }"
              />
            </div>
            <span class="font-mono text-xs font-medium text-[hsl(var(--muted-foreground))] whitespace-nowrap">
              {{ stats.done }}/{{ stats.total }} ({{ progressPercent }}%)
            </span>
          </div>

          <!-- 结构化运行摘要条（耗时、传输体积、平均吞吐、已删源与失败原因汇总） -->
          <div class="mx-5 mb-3 rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] px-3.5 py-2.5 space-y-2">
            <div class="flex flex-wrap items-center justify-between gap-2 text-xs">
              <div class="flex flex-wrap items-center gap-x-4 gap-y-1 text-[hsl(var(--muted-foreground))]">
                <span class="inline-flex items-center gap-1.5">
                  <span>耗时</span>
                  <strong class="font-mono text-[hsl(var(--foreground))]">{{ durationText }}</strong>
                </span>
                <span class="inline-flex items-center gap-1.5">
                  <span>已传体积</span>
                  <strong class="font-mono text-[hsl(var(--foreground))]">
                    {{ effectiveDoneBytes > 0 ? formatBytes(effectiveDoneBytes) : '—' }}
                    <template v-if="effectiveTotalBytes > 0"> / {{ formatBytes(effectiveTotalBytes) }}</template>
                  </strong>
                </span>
                <span class="inline-flex items-center gap-1.5">
                  <span>平均吞吐</span>
                  <strong class="font-mono text-emerald-600 dark:text-emerald-400">{{ throughputText }}</strong>
                </span>
                <span v-if="stats.sourceDeleted > 0" class="inline-flex items-center gap-1.5">
                  <span>已删源文件</span>
                  <strong class="font-mono text-amber-600 dark:text-amber-400">{{ stats.sourceDeleted }} 个</strong>
                </span>
              </div>
              <button
                v-if="failedFileEvents.length > 0"
                type="button"
                class="inline-flex items-center gap-1 rounded-md border border-rose-500/35 bg-rose-500/10 px-2 py-0.5 text-[11px] font-medium text-rose-600 transition hover:bg-rose-500/20 dark:text-rose-400 cursor-pointer"
                @click="copyFailedList"
              >
                一键复制失败清单 ({{ failedFileEvents.length }})
              </button>
            </div>
            <div
              v-if="failureReasonSummary.length > 0"
              class="flex flex-wrap items-center gap-1.5 border-t border-[hsl(var(--border)/0.6)] pt-2 text-[11px]"
            >
              <span class="font-medium text-rose-600 dark:text-rose-400">失败归因：</span>
              <button
                v-for="item in failureReasonSummary"
                :key="item.reason"
                type="button"
                class="inline-flex max-w-[280px] items-center gap-1 rounded-full border border-rose-500/30 bg-rose-500/10 px-2 py-0.5 text-rose-700 transition hover:bg-rose-500/20 dark:text-rose-300 cursor-pointer"
                :title="item.reason"
                @click="activeTab = 'files'; fileStatusFilter = 'failed'; filePage = 1"
              >
                <span class="truncate">{{ item.reason }}</span>
                <span class="shrink-0 font-mono font-semibold">×{{ item.count }}</span>
              </button>
            </div>
          </div>

          <!-- Tabs + 筛选 -->
          <div class="flex flex-wrap items-center justify-between gap-2 border-b border-[hsl(var(--border))] px-5">
            <div class="flex items-center gap-0">
            <button
              class="relative px-4 py-2 text-sm font-medium transition-colors"
              :class="activeTab === 'files' ? 'text-[hsl(var(--foreground))]' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
              @click="activeTab = 'files'"
            >
              文件明细
              <span v-if="fileEventsMap.size" class="ml-1 text-[10px] opacity-60">({{ fileEventsMap.size }})</span>
              <span v-if="activeTab === 'files'" class="absolute bottom-0 left-0 right-0 h-0.5 bg-[hsl(var(--primary))]" />
            </button>
            <button
              class="relative px-4 py-2 text-sm font-medium transition-colors"
              :class="activeTab === 'logs' ? 'text-[hsl(var(--foreground))]' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
              @click="activeTab = 'logs'"
            >
              原始日志
              <span v-if="rawLogs.length" class="ml-1 text-[10px] opacity-60">({{ rawLogs.length }})</span>
              <span v-if="activeTab === 'logs'" class="absolute bottom-0 left-0 right-0 h-0.5 bg-[hsl(var(--primary))]" />
            </button>
            </div>
            <div v-if="activeTab === 'files'" class="flex flex-wrap items-center gap-1.5 py-1.5 text-xs">
              <button
                type="button"
                class="rounded-full px-2.5 py-0.5 transition cursor-pointer"
                :class="fileStatusFilter === 'all' ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]' : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'"
                @click="fileStatusFilter = 'all'; filePage = 1"
              >
                全部 ({{ fileEventsMap.size }})
              </button>
              <button
                type="button"
                class="rounded-full px-2.5 py-0.5 transition cursor-pointer"
                :class="fileStatusFilter === 'failed' ? 'bg-red-500 text-white' : 'bg-red-500/12 text-red-600 dark:text-red-400'"
                @click="fileStatusFilter = 'failed'; filePage = 1"
              >
                仅失败 ({{ failedFileEvents.length }})
              </button>
              <button
                type="button"
                class="rounded-full px-2.5 py-0.5 transition cursor-pointer"
                :class="fileStatusFilter === 'success' ? 'bg-emerald-600 text-white' : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'"
                @click="fileStatusFilter = 'success'; filePage = 1"
              >
                已同步
              </button>
              <button
                v-if="failedFileEvents.length > 0"
                type="button"
                class="rounded-full border border-[hsl(var(--border))] px-2.5 py-0.5 text-[11px] text-[hsl(var(--foreground))] hover:bg-[hsl(var(--muted))] cursor-pointer"
                @click="copyFailedList"
              >
                复制失败清单
              </button>
            </div>
          </div>

          <!-- Tab Content -->
          <div class="flex-1 overflow-hidden">
            <!-- Files Tab -->
            <div v-show="activeTab === 'files'" class="h-full flex flex-col">
              <!-- Table Header -->
              <div class="grid grid-cols-[70px_60px_1fr_80px_140px] gap-1 px-4 py-2 text-xs font-medium text-[hsl(var(--muted-foreground))] border-b border-[hsl(var(--border))]">
                <span class="cursor-pointer select-none" @click="toggleSort('status')">状态 {{ fileSortBy === 'status' ? (fileSortOrder === 'desc' ? '↓' : '↑') : '' }}</span>
                <span>动作</span>
                <span>路径</span>
                <span>大小</span>
                <span class="cursor-pointer select-none" @click="toggleSort('ts')">信息/时间 {{ fileSortBy === 'ts' ? (fileSortOrder === 'desc' ? '↓' : '↑') : '' }}</span>
              </div>
              <!-- Table Body -->
              <div ref="fileContainerRef" class="flex-1 overflow-y-auto">
                <div
                  v-if="fileEventsMap.size === 0"
                  class="flex h-full items-center justify-center text-sm text-[hsl(var(--muted-foreground))] opacity-60"
                >
                  {{ status === 'connecting' ? '正在连接...' : '暂无文件事件' }}
                </div>
                <SyncFileRow
                  v-for="(ev, idx) in filePageItems"
                  :key="ev.path || idx"
                  :ev="ev"
                />
              </div>
              <!-- Pagination -->
              <div v-if="sortedFileEvents.length > 0" class="flex items-center justify-between px-3 py-2 border-t border-[hsl(var(--border))] text-xs">
                <div class="text-[hsl(var(--muted-foreground))]">
                  {{ (filePage - 1) * filePageSize + 1 }}-{{ Math.min(filePage * filePageSize, sortedFileEvents.length) }} / 共 {{ sortedFileEvents.length }} 条
                </div>
                <div class="flex items-center gap-2">
                  <select v-model.number="filePageSize" @change="filePage = 1" class="rounded border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-1 py-0.5 text-xs text-[hsl(var(--foreground))]">
                    <option :value="50">50条/页</option>
                    <option :value="100">100条/页</option>
                    <option :value="200">200条/页</option>
                  </select>
                  <button :disabled="filePage <= 1" @click="filePage--" class="px-1.5 disabled:opacity-30">◀</button>
                  <span>{{ filePage }} / {{ fileTotalPages }}</span>
                  <button :disabled="filePage >= fileTotalPages" @click="filePage++" class="px-1.5 disabled:opacity-30">▶</button>
                </div>
              </div>
            </div>

            <!-- Logs Tab -->
            <div v-show="activeTab === 'logs'" class="h-full flex flex-col bg-[#0d1117]">
              <div class="flex items-center justify-between border-b border-white/10 bg-[#161b22] px-4 py-1.5 text-[11px] text-slate-400">
                <div class="flex items-center gap-2">
                  <span class="inline-flex gap-1">
                    <span class="h-2.5 w-2.5 rounded-full bg-rose-500/75" />
                    <span class="h-2.5 w-2.5 rounded-full bg-amber-400/75" />
                    <span class="h-2.5 w-2.5 rounded-full bg-emerald-500/75" />
                  </span>
                  <span class="font-mono">sync-console · {{ rawLogs.length }} 行</span>
                  <span v-if="trimmedLogLines > 0" class="text-amber-400">
                    （已省略最早 {{ trimmedLogLines }} 行）
                  </span>
                </div>
                <button
                  v-if="rawLogs.length > 0"
                  type="button"
                  class="rounded-md border border-white/15 bg-white/5 px-2 py-0.5 text-[11px] text-slate-200 transition hover:bg-white/15 cursor-pointer"
                  @click="copyRawLogs"
                >
                  复制日志
                </button>
              </div>
              <div
                ref="logContainerRef"
                class="flex-1 overflow-y-auto bg-[#0d1117] px-4 py-3.5 font-mono text-[12.5px] leading-6 text-slate-200 selection:bg-sky-500/35"
              >
                <div
                  v-if="rawLogs.length === 0"
                  class="flex h-full items-center justify-center text-slate-500"
                >
                  {{ status === 'connecting' ? '正在建立日志流连接...' : '暂无日志输出' }}
                </div>
                <div
                  v-for="(line, idx) in rawLogs"
                  :key="idx"
                  class="whitespace-pre-wrap break-all"
                  :class="{
                    'text-rose-400 font-medium': line.startsWith('[ERROR]') || line.startsWith('[fail]') || line.includes('同步失败'),
                    'text-emerald-400': line.startsWith('[DONE]') || line.startsWith('[SUCCESS]') || line.startsWith('[ok]') || line.startsWith('已同步:'),
                    'text-sky-400 font-semibold mt-1': line.startsWith('[STAGE]') || line.startsWith('==='),
                    'text-amber-300': line.startsWith('[skip]') || line.startsWith('[删源警告]'),
                  }"
                >{{ line }}</div>
              </div>
            </div>
          </div>

          <!-- Footer -->
          <div class="flex items-center justify-between border-t border-[hsl(var(--border))] px-5 py-3">
            <div class="text-xs text-[hsl(var(--muted-foreground))]">
              <template v-if="resultMessage">{{ resultMessage }}</template>
              <template v-else-if="stage">阶段: {{ stage }}</template>
            </div>
            <div class="flex items-center gap-2">
              <button
                v-if="status !== 'running' && (stats.failed > 0 || failedFileEvents.length > 0)"
                class="inline-flex items-center gap-1.5 rounded-md bg-red-600 px-3 py-1.5 text-xs font-medium text-white transition-colors hover:bg-red-700 cursor-pointer"
                @click="handleRetryFailedClick"
              >
                一键重试失败文件 ({{ Math.max(stats.failed, failedFileEvents.length) }})
              </button>
              <button
                v-if="status === 'running'"
                class="inline-flex items-center gap-1.5 rounded-md bg-[hsl(var(--destructive))] px-3 py-1.5 text-xs font-medium text-[hsl(var(--destructive-foreground))] transition-colors hover:bg-[hsl(var(--destructive))]/90"
                @click="handleStop"
              >
                <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                  <rect x="6" y="6" width="12" height="12" rx="2" />
                </svg>
                停止执行
              </button>
              <button
                v-else
                class="inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs font-medium text-[hsl(var(--muted-foreground))] transition-colors hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))]"
                @click="close"
              >
                关闭
              </button>
            </div>
          </div>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
.sync-log-dialog-enter-active,
.sync-log-dialog-leave-active {
  transition: opacity 0.2s ease;
}
.sync-log-dialog-enter-active > div:last-child,
.sync-log-dialog-leave-active > div:last-child {
  transition: transform 0.2s ease;
}
.sync-log-dialog-enter-from,
.sync-log-dialog-leave-to {
  opacity: 0;
}
.sync-log-dialog-enter-from > div:last-child,
.sync-log-dialog-leave-to > div:last-child {
  transform: scale(0.95);
}
</style>
