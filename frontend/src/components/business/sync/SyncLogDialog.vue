<script setup lang="ts">
import BaseModal from '@/components/ui/BaseModal.vue'
import { ref, reactive, watch, nextTick, onBeforeUnmount, computed } from 'vue'
import { copyToClipboard } from '@/lib/clipboard'
import SyncFileRow from '@/components/business/sync/SyncFileRow.vue'
import { useStreamLog } from '@/composables/useStreamLog'
import { fetchSyncExecutionLatest, fetchSyncExecutionFiles, fetchSyncExecutions, cancelSyncExecution } from '@/api/syncTasks'
import type { SyncExecutionItem } from '@/types/syncTasks'
import { useToast } from '@/composables/useToast'
import { parseServerDate } from '@/lib/datetime'
import {
  displayFilePath,
  fileProgressPercent,
  formatElapsed,
  formatSize,
  formatSpeed,
  isActiveSyncStatus,
  isTerminalSyncStatus,
  transferModeMeta,
  type SyncFileEvent,
} from '@/lib/syncFile'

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
  method: 'GET',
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

const fileEventsMap = ref(new Map<string, SyncFileEvent>())
const rawLogs = ref<string[]>([])
const MAX_RAW_LOG_LINES = 5000
const trimmedLogLines = ref(0)
const stage = ref('')
const resultMessage = ref('')
const activeTab = ref<'files' | 'logs'>('files')

const logContainerRef = ref<HTMLDivElement | null>(null)
const fileContainerRef = ref<HTMLDivElement | null>(null)

// 竞态序号：切换历史/关闭弹窗时丢弃旧异步响应
let loadReqSeq = 0
let pollReqSeq = 0

function upsertFileEvent(
  incoming: Partial<SyncFileEvent> & { path?: string | null },
  source: 'sse' | 'poll' | 'history',
): boolean {
  const key = String(incoming?.path || '').trim()
  if (!key) return false
  const existing = fileEventsMap.value.get(key)
  const incomingStatus = String(incoming.status || existing?.status || 'syncing').trim().toLowerCase()
  const existingTerminal = existing ? isTerminalSyncStatus(existing.status) : false
  const incomingTerminal = isTerminalSyncStatus(incomingStatus)

  // 一旦进入终态，严禁回退为非终态
  if (existingTerminal && !incomingTerminal) {
    return false
  }

  const nextSize = incoming.size != null && Number(incoming.size) > 0
    ? Number(incoming.size)
    : (existing?.size ?? null)

  let nextDoneBytes: number | null = existing?.done_bytes ?? null
  let nextPct: number | null = existing?.progress_percent ?? null
  let nextSpeed: number | null = existing?.speed_bps ?? null
  let nextElapsed: number | null = existing?.elapsed_s ?? null
  let nextRelPath = String(incoming.rel_path || existing?.rel_path || '').trim() || undefined
  let nextTransferMode = String(incoming.transfer_mode || existing?.transfer_mode || '').trim() || undefined
  let nextStageLabel = String(incoming.stage_label || existing?.stage_label || '').trim() || undefined
  let nextMessage: string | null = incoming.message ?? existing?.message ?? null

  if (incomingTerminal) {
    // 终态锁定并收口进度
    if (['success', 'done', 'copied'].includes(incomingStatus)) {
      nextPct = 100
      nextDoneBytes = nextSize ?? incoming.done_bytes ?? existing?.done_bytes ?? null
    } else if (incoming.done_bytes != null) {
      nextDoneBytes = Number(incoming.done_bytes)
    }
    if (incoming.speed_bps != null && Number(incoming.speed_bps) > 0) {
      nextSpeed = Number(incoming.speed_bps)
    }
    if (incoming.elapsed_s != null && Number(incoming.elapsed_s) > 0) {
      nextElapsed = Number(incoming.elapsed_s)
    }
  } else if (source === 'poll' && existing && isActiveSyncStatus(existing.status)) {
    // 活跃态下 DB 轮询行绝不擦除内存里更高精度的实时进度字段
    if (incoming.done_bytes != null && Number(incoming.done_bytes) > Number(existing.done_bytes || 0)) {
      nextDoneBytes = Number(incoming.done_bytes)
    }
    if (incoming.progress_percent != null && Number.isFinite(Number(incoming.progress_percent))) {
      const incPct = Number(incoming.progress_percent)
      const exPct = existing.progress_percent != null ? Number(existing.progress_percent) : -1
      if (incPct >= exPct) nextPct = incPct
    }
    if (incoming.speed_bps != null && Number(incoming.speed_bps) > 0) {
      nextSpeed = Number(incoming.speed_bps)
    }
    if (incoming.elapsed_s != null && Number(incoming.elapsed_s) > Number(existing.elapsed_s || 0)) {
      nextElapsed = Number(incoming.elapsed_s)
    }
    if (!incoming.message && existing.message) {
      nextMessage = existing.message
    }
  } else {
    if (incoming.done_bytes != null && Number.isFinite(Number(incoming.done_bytes))) {
      nextDoneBytes = Math.max(Number(existing?.done_bytes || 0), Number(incoming.done_bytes))
    }
    if (incoming.progress_percent != null && Number.isFinite(Number(incoming.progress_percent))) {
      nextPct = Number(incoming.progress_percent)
    }
    if (incoming.speed_bps != null && Number.isFinite(Number(incoming.speed_bps))) {
      nextSpeed = Number(incoming.speed_bps)
    }
    if (incoming.elapsed_s != null && Number.isFinite(Number(incoming.elapsed_s))) {
      nextElapsed = Number(incoming.elapsed_s)
    }
  }

  const merged: SyncFileEvent = {
    ...(existing || {}),
    ...incoming,
    path: key,
    rel_path: nextRelPath,
    action: String(incoming.action || existing?.action || 'copy'),
    status: incomingStatus,
    size: nextSize,
    done_bytes: nextDoneBytes,
    progress_percent: nextPct,
    speed_bps: nextSpeed,
    elapsed_s: nextElapsed,
    transfer_mode: nextTransferMode,
    stage: incoming.stage ?? existing?.stage,
    stage_label: nextStageLabel,
    message: nextMessage,
    ts: String(incoming.ts || existing?.ts || ''),
  }
  fileEventsMap.value.set(key, merged)
  return true
}

function ingestEventBatch(
  events: unknown,
  source: 'sse' | 'poll' | 'history',
): boolean {
  if (!Array.isArray(events) || events.length === 0) return false
  let changed = false
  for (const item of events) {
    if (item && typeof item === 'object' && 'path' in item) {
      if (upsertFileEvent(item as Partial<SyncFileEvent> & { path: string }, source)) {
        changed = true
      }
    }
  }
  return changed
}

function flushFileEventsMap() {
  fileEventsMap.value = new Map(fileEventsMap.value)
}

function finalizeRemainingActiveEvents(finalStatus: string) {
  const normFinal = String(finalStatus || '').trim().toLowerCase()
  const targetStatus = normFinal === 'failed'
    ? 'failed'
    : normFinal === 'aborted' || normFinal === 'cancelled'
      ? 'aborted'
      : 'success'
  let changed = false
  for (const [key, ev] of fileEventsMap.value) {
    if (isActiveSyncStatus(ev.status)) {
      fileEventsMap.value.set(key, {
        ...ev,
        status: targetStatus,
        progress_percent: targetStatus === 'success' ? 100 : ev.progress_percent,
        done_bytes: targetStatus === 'success' ? (ev.size ?? ev.done_bytes ?? null) : ev.done_bytes,
      })
      changed = true
    }
  }
  if (changed) flushFileEventsMap()
}

// --- SSE ---
const streamUrl = ref('')
const streamMethod = ref<'GET' | 'POST'>('GET')
const { start, stop, isConnected } = useStreamLog({
  url: streamUrl,
  method: streamMethod,
  onMessage(data: any) {
    const type = data.type || 'log'
    switch (type) {
      case 'init':
        status.value = 'running'
        if (data.execution_id) {
          setCurrentExecutionId(data.execution_id)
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
      case 'progress': {
        stats.total = data.total_files ?? stats.total
        stats.done = data.done_files ?? stats.done
        stats.copied = data.copied_files ?? data.success_files ?? stats.copied
        stats.deleted = data.deleted_files ?? stats.deleted
        stats.skipped = data.skipped_files ?? stats.skipped
        stats.failed = data.failed_files ?? stats.failed
        if (data.total_bytes != null) stats.totalBytes = Number(data.total_bytes) || 0
        if (data.done_bytes != null) stats.doneBytes = Math.max(stats.doneBytes, Number(data.done_bytes) || 0)
        if (data.source_deleted_files != null) stats.sourceDeleted = Number(data.source_deleted_files) || 0

        let changed = false
        if (ingestEventBatch(data.recent_events, 'sse')) changed = true
        if (ingestEventBatch(data.active_files, 'sse')) changed = true
        if (data.event && data.event.path) {
          if (upsertFileEvent(data.event, 'sse')) changed = true
        }
        if (changed) {
          flushFileEventsMap()
        }
        break
      }
      case 'done':
        status.value = data.status === 'failed' ? 'error' : 'done'
        resultMessage.value = data.message || ''
        if (!finishedAt.value) finishedAt.value = new Date().toISOString()
        stopElapsedTicker()
        finalizeRemainingActiveEvents(String(data.status || 'success'))
        break
      case 'error':
        status.value = 'error'
        resultMessage.value = data.message || '发生错误'
        stopElapsedTicker()
        break
    }
  },
  onDone() {
    if (status.value !== 'error') {
      status.value = 'done'
    }
    stopElapsedTicker()
    emit('done')
  },
  onError(err: Error) {
    status.value = 'error'
    stopElapsedTicker()
    rawLogs.value.push(`[ERROR] ${err.message}`)
  },
})

// --- Helpers ---
function scrollLogsToBottom() {
  const el = logContainerRef.value
  if (el) el.scrollTop = el.scrollHeight
}

function connect(url: string, method: 'GET' | 'POST') {
  stop()
  stopPolling()
  streamUrl.value = url
  streamMethod.value = method
  viewingHistory.value = false
  selectedHistoryId.value = null
  status.value = 'connecting'
  rawLogs.value = []
  trimmedLogLines.value = 0
  fileEventsMap.value = new Map()
  filePage.value = 1
  Object.assign(stats, { total: 0, done: 0, copied: 0, deleted: 0, skipped: 0, failed: 0,
    totalBytes: 0, doneBytes: 0, sourceDeleted: 0 })
  startedAt.value = null
  finishedAt.value = null
  stage.value = ''
  resultMessage.value = ''
  setCurrentExecutionId(0)
  startElapsedTicker()
  start()
  startPolling()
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
  } catch {
    // ignore stop race
  }
  stop()
  stopPolling()
  stopElapsedTicker()
  finalizeRemainingActiveEvents('aborted')
  status.value = 'done'
  emit('done')
}

// --- File table sort, filter & pagination + 历史报告切换 ---
const fileSortBy = ref<'ts' | 'status'>('ts')
const fileSortOrder = ref<'desc' | 'asc'>('desc')
const fileStatusFilter = ref<'all' | 'syncing' | 'success' | 'skipped' | 'failed'>('all')
const filePage = ref(1)
const filePageSize = ref(50)

const historyList = ref<SyncExecutionItem[]>([])
const selectedHistoryId = ref<number | null>(null)
const viewingHistory = ref(false)
const activeExecutionIdRef = ref<number>(0)

const activeTransfers = computed(() =>
  [...fileEventsMap.value.values()].filter((ev) => isActiveSyncStatus(ev.status)),
)

const failedFileEvents = computed(() =>
  [...fileEventsMap.value.values()].filter((ev) => String(ev.status || '').toLowerCase() === 'failed'),
)

const successFileEvents = computed(() =>
  [...fileEventsMap.value.values()].filter((ev) => ['success', 'done', 'copied'].includes(String(ev.status || '').toLowerCase())),
)

const skippedFileEvents = computed(() =>
  [...fileEventsMap.value.values()].filter((ev) => String(ev.status || '').toLowerCase() === 'skipped'),
)

const filteredFileEvents = computed(() => {
  const all = [...fileEventsMap.value.values()]
  if (fileStatusFilter.value === 'all') return all
  if (fileStatusFilter.value === 'syncing') {
    return all.filter((ev) => isActiveSyncStatus(ev.status))
  }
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
  const statusOrder: Record<string, number> = {
    syncing: 0,
    running: 0,
    pending: 1,
    failed: 2,
    success: 3,
    done: 3,
    copied: 3,
    skipped: 4,
    aborted: 5,
  }
  items.sort((a, b) => {
    // 活跃文件默认置顶，方便一眼定位正在传输项
    const aActive = isActiveSyncStatus(a.status) ? 0 : 1
    const bActive = isActiveSyncStatus(b.status) ? 0 : 1
    if (aActive !== bActive) return aActive - bActive

    if (fileSortBy.value === 'ts') {
      return fileSortOrder.value === 'desc'
        ? (b.ts || '').localeCompare(a.ts || '')
        : (a.ts || '').localeCompare(b.ts || '')
    }
    const oa = statusOrder[String(a.status || '').toLowerCase()] ?? 9
    const ob = statusOrder[String(b.status || '').toLowerCase()] ?? 9
    return fileSortOrder.value === 'desc' ? oa - ob : ob - oa
  })
  return items
})

function formatExecOptionLabel(ex: SyncExecutionItem): string {
  const d = parseServerDate(ex.started_at)
  const ts = d ? d.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false }) : ex.started_at
  const stMap: Record<string, string> = { running: '运行中', success: '成功', failed: '部分失败', aborted: '已停止', cancelled: '已取消' }
  const failedCnt = Number(ex.stats?.failed_files || 0)
  return `#${ex.id} · ${ts} · ${stMap[ex.status] || ex.status}${failedCnt > 0 ? ` (失败 ${failedCnt})` : ''}`
}

async function loadHistoryList(seq: number) {
  const tid = resolveTaskId()
  if (!tid) return
  try {
    const list = await fetchSyncExecutions(tid)
    if (seq !== loadReqSeq || !props.visible) return
    historyList.value = list
  } catch {
    if (seq === loadReqSeq) historyList.value = []
  }
}

async function loadHistoryExecution(execId: number) {
  const tid = resolveTaskId()
  if (!tid) return
  const seq = ++loadReqSeq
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
  if (Array.isArray(st.recent_events)) {
    ingestEventBatch(st.recent_events, 'history')
  }
  if (found?.status === 'running' && st.active_files) {
    const activeList = Array.isArray(st.active_files) ? st.active_files : Object.values(st.active_files || {})
    ingestEventBatch(activeList, 'history')
  }
  flushFileEventsMap()
  try {
    const pageData = await fetchSyncExecutionFiles(tid, execId, { limit: 1000, offset: 0 })
    if (seq !== loadReqSeq || !props.visible) return
    for (const f of pageData.items || []) {
      upsertFileEvent(
        {
          ts: f.updated_at || f.created_at || '',
          action: f.action,
          status: f.status,
          path: f.path,
          size: f.size ?? null,
          message: f.message ?? null,
        },
        'history',
      )
    }
    flushFileEventsMap()
  } catch {
    if (seq === loadReqSeq) toast.error('加载历史执行文件明细失败')
  }
}

function handleHistoryChange(ev: Event) {
  const raw = (ev.target as HTMLSelectElement).value
  if (!raw || raw === '__LIVE__') {
    const taskId = resolveTaskId()
    if (!taskId) return
    loadReqSeq += 1
    connect(`/api/sync-tasks/${taskId}/log/stream`, 'GET')
    return
  }
  const id = Number(raw)
  if (Number.isFinite(id) && id > 0) {
    loadHistoryExecution(id)
  }
}

async function copyTextSafe(text: string): Promise<boolean> {
  return copyToClipboard(text)
}

async function copyFailedList() {
  const lines = failedFileEvents.value.map((f) => `${f.path}\t${f.message || '未知原因'}`)
  if (!lines.length) return
  const ok = await copyTextSafe(lines.join('\n'))
  if (ok) {
    toast.success(`已复制 ${lines.length} 条失败文件与原因`)
  } else {
    toast.error('复制失败，请手动查看失败列表')
  }
}

async function copyRawLogs() {
  if (!rawLogs.value.length) return
  const ok = await copyTextSafe(rawLogs.value.join('\n'))
  if (ok) {
    toast.success(`已复制 ${rawLogs.value.length} 行执行日志`)
  } else {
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
    } else if (isActiveSyncStatus(st) && ev.done_bytes && ev.done_bytes > 0) {
      sum += Number(ev.done_bytes)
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
  scheduleNextPoll(0)
}

function stopPolling() {
  pollReqSeq += 1
  if (pollTimer) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
}

function scheduleNextPoll(delayMs: number) {
  if (pollTimer) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
  pollTimer = setTimeout(async () => {
    if (!props.visible || viewingHistory.value) return
    if (pollInFlight) {
      scheduleNextPoll(5000)
      return
    }
    pollInFlight = true
    const startTime = Date.now()
    const seq = ++pollReqSeq

    try {
      await pollOnce(seq)
    } finally {
      pollInFlight = false
      const elapsed = Date.now() - startTime

      if (props.visible && !viewingHistory.value && (status.value === 'running' || status.value === 'connecting')) {
        scheduleNextPoll(elapsed > 2500 ? 8000 : elapsed > 800 ? 5000 : 3000)
      }
    }
  }, delayMs)
}

async function pollOnce(seq: number) {
  const taskId = resolveTaskId()
  if (!taskId) return
  try {
    const exe = await fetchSyncExecutionLatest(taskId, { max_log_chars: 200 })
    if (!exe || seq !== pollReqSeq || !props.visible || viewingHistory.value) return

    const exeId = exe.id || 0

    if (currentExecutionId > 0 && exeId > 0 && exeId !== currentExecutionId) {
      if (exeId > currentExecutionId) {
        setCurrentExecutionId(exeId)
      } else {
        return
      }
    }

    if (currentExecutionId === 0 && exeId > 0) {
      if (exe.status === 'running') {
        setCurrentExecutionId(exeId)
      } else if (isConnected.value || status.value === 'connecting' || status.value === 'running') {
        return
      } else {
        setCurrentExecutionId(exeId)
      }
    }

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

    let changed = false
    if (ingestEventBatch(s.recent_events, 'poll')) changed = true
    if ((exe.status === 'running' || exe.status === 'pending') && s.active_files) {
      const activeArr = Array.isArray(s.active_files) ? s.active_files : Object.values(s.active_files || {})
      if (ingestEventBatch(activeArr, 'poll')) changed = true
    }

    if (currentExecutionId > 0 && exeId === currentExecutionId) {
      const filesData = await fetchSyncExecutionFiles(taskId, currentExecutionId, { offset: 0, limit: 500 })
      if (seq !== pollReqSeq || !props.visible || viewingHistory.value) return
      if (filesData && Array.isArray(filesData.items)) {
        for (const f of filesData.items) {
          if (f.path) {
            if (
              upsertFileEvent(
                {
                  path: f.path,
                  status: f.status || 'syncing',
                  action: f.action || 'copy',
                  size: f.size ?? null,
                  message: f.message || null,
                  ts: f.updated_at || '',
                },
                'poll',
              )
            ) {
              changed = true
            }
          }
        }
      }
    }
    if (changed) flushFileEventsMap()

    if (exe.status && exe.status !== 'running' && exe.status !== 'pending') {
      finalizeRemainingActiveEvents(exe.status)
      if (!isConnected.value) {
        stopPolling()
        if (status.value === 'running' || status.value === 'connecting') {
          status.value = exe.status === 'failed' ? 'error' : 'done'
          resultMessage.value = exe.message || ''
        }
      }
    }
  } catch (e) {
    console.warn('[SyncLogDialog] poll failed:', e)
  }
}

// --- Lifecycle ---
watch(
  () => [props.visible, props.url, props.initialExecutionId] as const,
  async ([val, url, initExecId]) => {
    if (val) {
      const seq = ++loadReqSeq
      fileStatusFilter.value = 'all'
      await loadHistoryList(seq)
      if (seq !== loadReqSeq || !props.visible) return
      if (initExecId && initExecId > 0) {
        await loadHistoryExecution(initExecId)
      } else {
        connect(url, props.method)
      }
    } else {
      loadReqSeq += 1
      stop()
      stopPolling()
      stopElapsedTicker()
    }
  },
)

onBeforeUnmount(() => {
  loadReqSeq += 1
  stop()
  stopPolling()
  stopElapsedTicker()
})
</script>

<template>
  <BaseModal
    :open="visible"
    hide-header
    width="w-[92vw] max-w-5xl"
    z-class="z-[90]"
    content-class="h-[90dvh] sm:h-[85dvh]"
    @close="close"
  >
          <!-- Header -->
          <div class="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.22)] px-4 py-2.5 sm:px-5 sm:py-3.5">
            <div class="flex min-w-0 flex-1 flex-wrap items-center gap-2 sm:gap-2.5">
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
                class="h-7 max-w-full rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 text-xs text-[hsl(var(--foreground))] sm:max-w-[260px]"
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
              class="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-[hsl(var(--muted-foreground))] transition-colors hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))] cursor-pointer"
              @click="close"
            >
              <svg xmlns="http://www.w3.org/2000/svg" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                <line x1="18" y1="6" x2="6" y2="18" />
                <line x1="6" y1="6" x2="18" y2="18" />
              </svg>
            </button>
          </div>

          <!-- Stats Cards -->
          <div class="grid shrink-0 grid-cols-4 gap-1.5 px-4 pt-2.5 pb-2 sm:gap-2.5 sm:px-5 sm:pt-3.5 sm:pb-2.5">
            <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.3)] px-1.5 py-1.5 text-center sm:px-3 sm:py-2.5">
              <div class="font-mono text-base font-bold text-[hsl(var(--foreground))] sm:text-xl">{{ stats.total }}</div>
              <div class="mt-0.5 text-[10px] text-[hsl(var(--muted-foreground))] sm:text-[11px]">总文件</div>
            </div>
            <div class="rounded-xl border border-emerald-500/25 bg-emerald-500/[0.08] px-1.5 py-1.5 text-center sm:px-3 sm:py-2.5">
              <div class="font-mono text-base font-bold text-emerald-500 sm:text-xl">{{ stats.copied + stats.deleted }}</div>
              <div class="mt-0.5 text-[10px] text-[hsl(var(--muted-foreground))] sm:text-[11px]">已同步</div>
            </div>
            <div class="rounded-xl border border-amber-500/25 bg-amber-500/[0.08] px-1.5 py-1.5 text-center sm:px-3 sm:py-2.5">
              <div class="font-mono text-base font-bold text-amber-500 sm:text-xl">{{ stats.skipped }}</div>
              <div class="mt-0.5 text-[10px] text-[hsl(var(--muted-foreground))] sm:text-[11px]">已跳过</div>
            </div>
            <div class="rounded-xl border border-rose-500/25 bg-rose-500/[0.08] px-1.5 py-1.5 text-center sm:px-3 sm:py-2.5">
              <div class="font-mono text-base font-bold text-rose-500 sm:text-xl">{{ stats.failed }}</div>
              <div class="mt-0.5 text-[10px] text-[hsl(var(--muted-foreground))] sm:text-[11px]">失败</div>
            </div>
          </div>

          <!-- Progress Bar -->
          <div class="flex shrink-0 items-center gap-3 px-4 pb-2 sm:px-5 sm:pb-2.5">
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

          <!-- 顶部「正在传输」类 CASX 实时进度焦点区 -->
          <div
            v-if="activeTransfers.length > 0 && (status === 'running' || status === 'connecting')"
            class="mx-4 mb-2 shrink-0 rounded-xl border border-sky-500/30 bg-sky-500/[0.06] px-3 py-2 sm:mx-5 sm:mb-2.5 sm:px-3.5 sm:py-2.5"
          >
            <div class="mb-2 flex items-center justify-between gap-2 text-xs">
              <div class="flex items-center gap-2 font-medium text-sky-700 dark:text-sky-300">
                <span class="h-2 w-2 animate-pulse rounded-full bg-sky-500" />
                <span>正在传输 ({{ activeTransfers.length }})</span>
              </div>
              <span class="text-[11px] text-[hsl(var(--muted-foreground))]">实时单文件字节进度</span>
            </div>
            <div class="max-h-24 space-y-2 overflow-y-auto pr-0.5 sm:max-h-32">
              <div
                v-for="item in activeTransfers"
                :key="item.path"
                class="rounded-lg border border-[hsl(var(--border)/0.65)] bg-[hsl(var(--background)/0.75)] px-2.5 py-1.5 text-xs"
              >
                <div class="flex flex-wrap items-center justify-between gap-2">
                  <div class="flex min-w-0 flex-1 items-center gap-1.5">
                    <span
                      class="shrink-0 rounded border px-1.5 py-0.5 text-[10px] font-medium"
                      :class="transferModeMeta(item.transfer_mode, item.action, item.status).className"
                    >
                      {{ item.stage_label || transferModeMeta(item.transfer_mode, item.action, item.status).label }}
                    </span>
                    <span class="min-w-0 flex-1 truncate font-medium text-[hsl(var(--foreground))]" :title="item.path">
                      {{ displayFilePath(item) }}
                    </span>
                  </div>
                  <div class="flex shrink-0 items-center gap-2 font-mono text-[11px]">
                    <span class="text-[hsl(var(--muted-foreground))]">
                      <template v-if="item.size && item.size > 0">
                        {{ formatSize(Math.min(Number(item.done_bytes || 0), Number(item.size))) }} / {{ formatSize(item.size) }}
                      </template>
                      <template v-else-if="item.done_bytes && item.done_bytes > 0">
                        {{ formatSize(item.done_bytes) }}
                      </template>
                    </span>
                    <span v-if="formatSpeed(item.speed_bps)" class="font-medium text-emerald-600 dark:text-emerald-400">
                      {{ formatSpeed(item.speed_bps) }}
                    </span>
                    <span v-if="formatElapsed(item.elapsed_s)" class="text-[hsl(var(--muted-foreground))]">
                      {{ formatElapsed(item.elapsed_s) }}
                    </span>
                  </div>
                </div>
                <div class="mt-1.5 flex items-center gap-2">
                  <div class="h-1.5 flex-1 overflow-hidden rounded-full bg-[hsl(var(--muted))]">
                    <div
                      v-if="fileProgressPercent(item) !== null"
                      class="h-full rounded-full bg-gradient-to-r from-[hsl(var(--primary))] to-sky-500 transition-all duration-300"
                      :style="{ width: `${fileProgressPercent(item)}%` }"
                    />
                    <div
                      v-else
                      class="h-full w-1/3 animate-pulse rounded-full bg-sky-500/75"
                    />
                  </div>
                  <span class="w-11 shrink-0 text-right font-mono text-[11px] font-semibold text-sky-700 dark:text-sky-300">
                    {{ fileProgressPercent(item) !== null ? `${fileProgressPercent(item)!.toFixed(1)}%` : '预检' }}
                  </span>
                </div>
              </div>
            </div>
          </div>

          <!-- 结构化运行摘要条（耗时、传输体积、平均吞吐、已删源与失败原因汇总） -->
          <div class="mx-4 mb-2 shrink-0 space-y-1.5 rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] px-3 py-2 sm:mx-5 sm:mb-3 sm:space-y-2 sm:px-3.5 sm:py-2.5">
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
              class="flex max-h-16 flex-wrap items-center gap-1.5 overflow-y-auto border-t border-[hsl(var(--border)/0.6)] pt-1.5 text-[11px] sm:max-h-none sm:pt-2"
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
          <div class="flex shrink-0 flex-wrap items-center justify-between gap-x-2 gap-y-0 border-b border-[hsl(var(--border))] px-4 sm:px-5">
            <div class="flex shrink-0 items-center gap-0">
              <button
                class="relative px-4 py-2 text-sm font-medium transition-colors cursor-pointer"
                :class="activeTab === 'files' ? 'text-[hsl(var(--foreground))]' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
                @click="activeTab = 'files'"
              >
                文件明细
                <span v-if="fileEventsMap.size" class="ml-1 text-[10px] opacity-60">({{ fileEventsMap.size }})</span>
                <span v-if="activeTab === 'files'" class="absolute bottom-0 left-0 right-0 h-0.5 bg-[hsl(var(--primary))]" />
              </button>
              <button
                class="relative px-4 py-2 text-sm font-medium transition-colors cursor-pointer"
                :class="activeTab === 'logs' ? 'text-[hsl(var(--foreground))]' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
                @click="activeTab = 'logs'"
              >
                原始日志
                <span v-if="rawLogs.length" class="ml-1 text-[10px] opacity-60">({{ rawLogs.length }})</span>
                <span v-if="activeTab === 'logs'" class="absolute bottom-0 left-0 right-0 h-0.5 bg-[hsl(var(--primary))]" />
              </button>
            </div>
            <div v-if="activeTab === 'files'" class="flex min-w-0 max-w-full flex-nowrap items-center gap-1.5 overflow-x-auto py-1.5 text-xs whitespace-nowrap sm:flex-wrap sm:overflow-visible">
              <button
                type="button"
                class="shrink-0 rounded-full px-2.5 py-0.5 transition cursor-pointer"
                :class="fileStatusFilter === 'all' ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]' : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'"
                @click="fileStatusFilter = 'all'; filePage = 1"
              >
                全部 ({{ fileEventsMap.size }})
              </button>
              <button
                type="button"
                class="shrink-0 rounded-full px-2.5 py-0.5 transition cursor-pointer"
                :class="fileStatusFilter === 'syncing' ? 'bg-sky-600 text-white' : 'bg-sky-500/12 text-sky-700 dark:text-sky-300'"
                @click="fileStatusFilter = 'syncing'; filePage = 1"
              >
                进行中 ({{ activeTransfers.length }})
              </button>
              <button
                type="button"
                class="shrink-0 rounded-full px-2.5 py-0.5 transition cursor-pointer"
                :class="fileStatusFilter === 'success' ? 'bg-emerald-600 text-white' : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'"
                @click="fileStatusFilter = 'success'; filePage = 1"
              >
                已同步 ({{ successFileEvents.length }})
              </button>
              <button
                type="button"
                class="shrink-0 rounded-full px-2.5 py-0.5 transition cursor-pointer"
                :class="fileStatusFilter === 'skipped' ? 'bg-amber-600 text-white' : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'"
                @click="fileStatusFilter = 'skipped'; filePage = 1"
              >
                已跳过 ({{ skippedFileEvents.length }})
              </button>
              <button
                type="button"
                class="shrink-0 rounded-full px-2.5 py-0.5 transition cursor-pointer"
                :class="fileStatusFilter === 'failed' ? 'bg-red-500 text-white' : 'bg-red-500/12 text-red-600 dark:text-red-400'"
                @click="fileStatusFilter = 'failed'; filePage = 1"
              >
                仅失败 ({{ failedFileEvents.length }})
              </button>
              <button
                v-if="failedFileEvents.length > 0"
                type="button"
                class="shrink-0 rounded-full border border-[hsl(var(--border))] px-2.5 py-0.5 text-[11px] text-[hsl(var(--foreground))] hover:bg-[hsl(var(--muted))] cursor-pointer"
                @click="copyFailedList"
              >
                复制失败清单
              </button>
            </div>
          </div>

          <!-- Tab Content -->
          <div class="min-h-0 flex-1 overflow-hidden">
            <!-- Files Tab -->
            <div v-show="activeTab === 'files'" class="flex h-full min-h-0 flex-col">
              <!-- Sort Toolbar -->
              <div class="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.18)] px-4 py-1.5 text-xs text-[hsl(var(--muted-foreground))]">
                <div class="flex items-center gap-3">
                  <button
                    type="button"
                    class="cursor-pointer select-none hover:text-[hsl(var(--foreground))]"
                    @click="toggleSort('status')"
                  >
                    按状态排序 {{ fileSortBy === 'status' ? (fileSortOrder === 'desc' ? '↓' : '↑') : '' }}
                  </button>
                  <button
                    type="button"
                    class="cursor-pointer select-none hover:text-[hsl(var(--foreground))]"
                    @click="toggleSort('ts')"
                  >
                    按时间排序 {{ fileSortBy === 'ts' ? (fileSortOrder === 'desc' ? '↓' : '↑') : '' }}
                  </button>
                </div>
                <span class="text-[11px]">活跃传输自动置顶 · 悬停文件名查看完整目标路径</span>
              </div>
              <!-- File Rows -->
              <div ref="fileContainerRef" class="min-h-0 flex-1 overflow-y-auto">
                <div
                  v-if="sortedFileEvents.length === 0"
                  class="flex h-full items-center justify-center text-sm text-[hsl(var(--muted-foreground))] opacity-60"
                >
                  {{ status === 'connecting' ? '正在连接...' : fileEventsMap.size === 0 ? '暂无文件事件' : '当前筛选条件下无匹配文件' }}
                </div>
                <SyncFileRow
                  v-for="(ev, idx) in filePageItems"
                  :key="ev.path || idx"
                  :ev="ev"
                />
              </div>
              <!-- Pagination -->
              <div v-if="sortedFileEvents.length > 0" class="flex shrink-0 flex-wrap items-center justify-between gap-2 border-t border-[hsl(var(--border))] px-3 py-2 text-xs">
                <div class="text-[hsl(var(--muted-foreground))]">
                  {{ (filePage - 1) * filePageSize + 1 }}-{{ Math.min(filePage * filePageSize, sortedFileEvents.length) }} / 共 {{ sortedFileEvents.length }} 条
                </div>
                <div class="flex items-center gap-2">
                  <select v-model.number="filePageSize" class="rounded border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-1 py-0.5 text-xs text-[hsl(var(--foreground))]" @change="filePage = 1">
                    <option :value="50">50条/页</option>
                    <option :value="100">100条/页</option>
                    <option :value="200">200条/页</option>
                  </select>
                  <button :disabled="filePage <= 1" class="px-1.5 disabled:opacity-30 cursor-pointer" @click="filePage--">◀</button>
                  <span>{{ filePage }} / {{ fileTotalPages }}</span>
                  <button :disabled="filePage >= fileTotalPages" class="px-1.5 disabled:opacity-30 cursor-pointer" @click="filePage++">▶</button>
                </div>
              </div>
            </div>

            <!-- Logs Tab -->
            <div v-show="activeTab === 'logs'" class="flex h-full min-h-0 flex-col bg-[#0d1117]">
              <div class="flex shrink-0 items-center justify-between border-b border-white/10 bg-[#161b22] px-4 py-1.5 text-[11px] text-slate-400">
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
                class="min-h-0 flex-1 overflow-y-auto bg-[#0d1117] px-4 py-3.5 font-mono text-[12.5px] leading-6 text-slate-200 selection:bg-sky-500/35"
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
          <div class="flex shrink-0 flex-wrap items-center justify-between gap-2 border-t border-[hsl(var(--border))] px-4 py-2.5 sm:px-5 sm:py-3">
            <div class="min-w-0 truncate text-xs text-[hsl(var(--muted-foreground))]">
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
                class="inline-flex items-center gap-1.5 rounded-md bg-[hsl(var(--destructive))] px-3 py-1.5 text-xs font-medium text-[hsl(var(--destructive-foreground))] transition-colors hover:bg-[hsl(var(--destructive))]/90 cursor-pointer"
                @click="handleStop"
              >
                <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                  <rect x="6" y="6" width="12" height="12" rx="2" />
                </svg>
                停止执行
              </button>
              <button
                v-else
                class="inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs font-medium text-[hsl(var(--muted-foreground))] transition-colors hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                @click="close"
              >
                关闭
              </button>
            </div>
          </div>
  </BaseModal>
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
