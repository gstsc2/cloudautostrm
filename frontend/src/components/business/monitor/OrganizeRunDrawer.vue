<script setup lang="ts">
import { episodeOrder, type EpisodeOrder } from '@/api/tmdb'
import { computed, defineAsyncComponent, onBeforeUnmount, reactive, ref, watch } from 'vue'
import {
  AlertTriangle,
  LayoutGrid,
  List,
  Loader2,
  Lock,
  Pencil,
  RefreshCw,
  Sparkles,
  Square,
  Unlock,
  Zap,
} from 'lucide-vue-next'

import {
  applyOrganizeTask,
  batchOverridePlanItems,
  deleteTaskOverride,
  fetchOrganizeRunBoard,
  fetchOrganizeRunDetail,
  fetchOrganizeTaskRuns,
  fetchTaskOverrides,
  overridePlanItem,
  stopOrganizeTask,
} from '@/api/monitorOrganize'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Skeleton } from '@/components/ui/skeleton'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import BaseModal from '@/components/ui/BaseModal.vue'
import { useToast } from '@/composables/useToast'
import { TASK_RUN, TASK_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import {
  formatDuration,
  formatTime,
  isEmptyOrganizeRun,
  organizeRunError,
  mediaTypeText,
  modeText,
  parseRunStats,
  planStatusPill,
  runStatsTiles,
  runStatusPill,
  runStatusText,
  stageText,
} from '@/lib/monitorOrganize'
import { useAuthStore } from '@/stores/auth'
import type {
  MonitorOverrideItem,
  MonitorTaskMediaType,
  OrganizePlanItem,
  OrganizeRunDetail,
  OrganizeRunItem,
  RunBoardResult,
} from '@/types/monitorOrganize'

import IdentifyOverrideDrawer from './IdentifyOverrideDrawer.vue'
import MonitorModal from './MonitorModal.vue'

const props = defineProps<{
  open: boolean
  taskId: number
  taskName: string
  /** 生成计划 / 执行后自动选中的运行 id */
  selectedRunId: number | null
}>()

const emit = defineEmits<{
  close: []
  /** 运行状态变化（用于刷新任务列表的 last_run_at） */
  changed: []
}>()

const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const canRun = computed(() => auth.permissions.includes(TASK_RUN))
const { toast } = useToast()

const runs = ref<OrganizeRunItem[]>([])
const detail = ref<OrganizeRunDetail | null>(null)
const board = ref<RunBoardResult | null>(null)
const overrides = ref<MonitorOverrideItem[]>([])
const loading = ref(false)
const loadingRunId = ref<number | null>(null)
const stopping = ref(false)
const applyingNow = ref(false)
const polling = ref(false)
const viewMode = ref<'board' | 'table' | 'overrides'>('board')
const hideZeroChangeRuns = ref(false)
const visibleRuns = computed(() => hideZeroChangeRuns.value
  ? runs.value.filter(run => !isEmptyOrganizeRun(run))
  : runs.value)
const detailHidden = computed(() => hideZeroChangeRuns.value && detail.value
  && !visibleRuns.value.some(run => run.id === detail.value?.id))

function runSummary(run: OrganizeRunItem) {
  const error = organizeRunError(run)
  return error ? '运行异常 · ' + error : run.message || '—'
}
const filterFlag = ref<'all' | 'needs_confirm' | 'unmatched' | 'ambiguous' | 'mismatch' | 'override'>('all')
const selectedIds = ref<number[]>([])
const batchConfirming = ref(false)
watch(filterFlag, () => { selectedIds.value = [] })
const inspectItemsRequested = ref(false)
const TmdbEpisodeGroupSelect = defineAsyncComponent(() =>
  import('../drama/createTask/TmdbAndNamingSection.vue').then(m => m.TmdbEpisodeGroupSelect),
)

function savedOrder(item: OrganizePlanItem & Partial<EpisodeOrder>) {
  const locked = overrides.value.find(o => o.locked && (
    (item.file_record_id && o.file_record_id === item.file_record_id) || (item.fid && o.fid === item.fid)
  )) as (MonitorOverrideItem & Partial<EpisodeOrder> & { episode_group_id?: string }) | undefined
  return episodeOrder(locked?.tmdb_id === item.tmdb_id ? locked : item)
}

const overrideDrawer = reactive({
  open: false,
  item: null as OrganizePlanItem | null,
})

function openIdentifyDrawer(item: OrganizePlanItem) {
  overrideDrawer.item = item
  overrideDrawer.open = true
}

async function handleIdentifySaved() {
  if (!detail.value) return
  await Promise.all([loadRunDetail(detail.value.id), loadOverrides()])
  emit('changed')
}

const editModal = reactive({
  open: false,
  saving: false,
  runId: null as number | null,
  item: null as OrganizePlanItem | null,
  form: {
    media_type: 'tv' as MonitorTaskMediaType,
    title: '',
    year: '' as string | number,
    season: '' as string | number,
    episode: '' as string | number,
    tmdb_id: '' as string | number,
    episodeOrder: episodeOrder(),
    category: '',
    skip: false,
    locked: true,
    note: '',
  },
})

const batchModal = reactive({
  open: false,
  saving: false,
  runId: null as number | null,
  form: {
    media_type: '' as '' | 'movie' | 'tv',
    title: '',
    year: '' as string | number,
    season: '' as string | number,
    tmdb_id: '' as string | number,
    episodeOrder: episodeOrder(),
    category: '',
    skip: '' as '' | 'true' | 'false',
    note: '',
  },
})

for (const modal of [editModal, batchModal]) {
  watch([() => modal.form.media_type, () => modal.form.tmdb_id], () => {
    modal.form.episodeOrder = episodeOrder()
  }, { flush: 'sync' })
}

let runTimer: ReturnType<typeof setInterval> | null = null

const hasRunning = computed(() => runs.value.some((item) => item.status === 'running'))
const runStats = computed(() => parseRunStats(detail.value?.stats_json))
const runError = computed(() => detail.value && organizeRunError(detail.value))
const statsTiles = computed(() => runStatsTiles(runStats.value))
const planItems = computed<OrganizePlanItem[]>(() => detail.value?.items || [])

const isDetailRunning = computed(() => detail.value?.status === 'running')
const progressMeta = computed(() => {
  const s = runStats.value
  const phase = String(s?.progress_phase || '').trim()
  const label = String(s?.progress_label || '').trim() || (phase === 'scan' ? '正在扫描目录' : '正在处理中')
  const done = Math.max(0, Number(s?.progress_done ?? 0) || 0)
  const total = Math.max(0, Number(s?.progress_total ?? 0) || 0)
  const file = String(s?.progress_file || '').trim()
  const percent = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : null
  return { phase, label, done, total, file, percent }
})
const recentProgressLogs = computed(() => {
  const raw = String(detail.value?.log_text || '').trim()
  if (!raw) return ''
  const lines = raw.split('\n')
  return lines.slice(-8).join('\n')
})

const filteredItems = computed(() => filterFlag.value === 'all' ? planItems.value : planItems.value.filter(matchesFilter))

function isSelectable(item: OrganizePlanItem) {
  return item.status !== 'applied'
}

const filteredWorks = computed(() => {
  const works = board.value?.works || []
  // 看板提供分组，使用最新明细，避免轮询后仍选中已移除或不再符合筛选条件的项目。
  const currentItems = new Map(filteredItems.value.map(item => [item.id, item]))
  return works
    .map(work => {
      const seasons = work.seasons
        .map(season => ({
          ...season,
          items: season.items.flatMap(item => currentItems.get(item.id) ?? []),
        }))
        .filter(season => season.items.length > 0)
      return { ...work, seasons, selectableItems: seasons.flatMap(season => season.items).filter(isSelectable) }
    })
    .filter(work => work.seasons.length > 0)
})

const selectableVisibleItems = computed(() => viewMode.value === 'board'
  ? filteredWorks.value.flatMap(work => work.selectableItems)
  : filteredItems.value.filter(isSelectable))
const selectedIdSet = computed(() => new Set(selectedIds.value))
const allVisibleSelected = computed(() => allSelected(selectableVisibleItems.value))
const someVisibleSelected = computed(() => partlySelected(selectableVisibleItems.value))
const batchBusy = computed(() => batchConfirming.value || batchModal.saving || loadingRunId.value !== null || loading.value)

watch(selectableVisibleItems, items => {
  if (!selectedIds.value.length) return
  const ids = new Set(items.map(item => item.id))
  selectedIds.value = selectedIds.value.filter(id => ids.has(id))
})

function allSelected(items: OrganizePlanItem[]) {
  return items.length > 0 && items.every(item => selectedIdSet.value.has(item.id))
}

function partlySelected(items: OrganizePlanItem[]) {
  return !allSelected(items) && items.some(item => selectedIdSet.value.has(item.id))
}

function toggleItems(items: OrganizePlanItem[]) {
  const clear = allSelected(items)
  const ids = new Set(selectedIds.value)
  for (const item of items) {
    if (clear) ids.delete(item.id)
    else ids.add(item.id)
  }
  selectedIds.value = [...ids]
}

function matchesFilter(item: OrganizePlanItem): boolean {
  switch (filterFlag.value) {
    case 'needs_confirm':
      return item.status === 'needs_confirm'
    case 'unmatched':
      return item.quality_flag === 'unmatched'
    case 'ambiguous':
      return item.quality_flag === 'ambiguous'
    case 'mismatch':
      return item.quality_flag === 'mismatch'
    case 'override':
      return Boolean(item.is_override)
    default:
      return true
  }
}

function qualityFlagLabel(flag?: string | null): string {
  const map: Record<string, string> = {
    unmatched: 'TMDB 未命中',
    ambiguous: '多版本待确认',
    mismatch: '疑似错配',
  }
  return flag ? map[flag] || flag : ''
}

function triggerText(trigger?: string | null): string {
  const map: Record<string, string> = {
    manual: '手动',
    schedule: '定时',
    internal_hook: '站内直推',
    watcher: '目录监控',
    offline_complete: '离线完成',
    life_event: '生活事件',
  }
  const key = String(trigger || '').trim()
  return key ? map[key] || key : '—'
}

function planStatusText(status?: string | null): string {
  const map: Record<string, string> = {
    applied: '已执行',
    planned: '已计划',
    skipped: '已跳过',
    needs_confirm: '待确认',
    failed: '失败',
    conflict: '冲突',
  }
  const key = String(status || '').trim()
  return key ? map[key] || key : '未知'
}

let runPollInFlight = false
let runPollAbort: AbortController | null = null
let runPollAttempts = 0
let drawerDisposed = false
let detailReqSeq = 0
let detailAbort: AbortController | null = null

function abortDetailRequest() {
  if (detailAbort) {
    detailAbort.abort()
    detailAbort = null
  }
}

function stopRunPolling() {
  if (runTimer) {
    clearInterval(runTimer)
    runTimer = null
  }
  if (runPollAbort) {
    runPollAbort.abort()
    runPollAbort = null
  }
  runPollAttempts = 0
  polling.value = false
}

function ensureRunPolling() {
  stopRunPolling()
  if (drawerDisposed || !props.open) return
  polling.value = true
  runTimer = setInterval(() => {
    void pollRuns()
  }, 1500)
}

async function loadOverrides() {
  if (!props.taskId) return
  try {
    overrides.value = await fetchTaskOverrides(props.taskId)
  } catch {
    overrides.value = []
  }
}

async function loadRunDetail(runId: number, opts?: { forceFull?: boolean }) {
  if (drawerDisposed || !props.open || !props.taskId) return
  if (!opts?.forceFull && detail.value?.id !== runId) {
    inspectItemsRequested.value = false
  }
  abortDetailRequest()
  const reqSeq = ++detailReqSeq
  const controller = new AbortController()
  detailAbort = controller
  loadingRunId.value = runId
  if (detail.value?.id !== runId) selectedIds.value = []
  try {
    const knownRunning = runs.value.find((item) => item.id === runId)?.status === 'running'
    const useLight = knownRunning && !opts?.forceFull && !inspectItemsRequested.value
    let d = await fetchOrganizeRunDetail(
      props.taskId,
      runId,
      useLight ? { include_items: false, log_tail: 20 } : undefined,
      controller.signal,
    )
    if (drawerDisposed || !props.open || reqSeq !== detailReqSeq) return
    if (useLight && d.status !== 'running') {
      d = await fetchOrganizeRunDetail(props.taskId, runId, undefined, controller.signal)
      if (drawerDisposed || !props.open || reqSeq !== detailReqSeq) return
    }
    if (detail.value?.id !== runId || d.status === 'running') board.value = null
    detail.value = d
    if (d.status !== 'running') {
      const nextBoard = await fetchOrganizeRunBoard(props.taskId, runId, controller.signal).catch(() => null)
      if (drawerDisposed || !props.open || reqSeq !== detailReqSeq) return
      board.value = nextBoard
    }
  } catch (error: any) {
    if (drawerDisposed || controller.signal.aborted || error?.code === 'ERR_CANCELED' || reqSeq !== detailReqSeq) return
    toast.error(extractErrorMessage(error, '加载运行详情失败'))
  } finally {
    if (detailAbort === controller) detailAbort = null
    if (reqSeq === detailReqSeq) loadingRunId.value = null
  }
}

function handleInspectRunningItems() {
  if (!detail.value) return
  inspectItemsRequested.value = true
  if (runPollAbort) {
    runPollAbort.abort()
    runPollAbort = null
  }
  abortDetailRequest()
  void loadRunDetail(detail.value.id, { forceFull: true })
}

function handleSelectViewMode(nextMode: 'board' | 'table' | 'overrides') {
  viewMode.value = nextMode
  if (nextMode === 'table' && isDetailRunning.value && !inspectItemsRequested.value) {
    handleInspectRunningItems()
  }
}

async function loadRuns(selectRunId?: number | null) {
  if (!props.taskId) return
  loading.value = true
  try {
    const [list] = await Promise.all([fetchOrganizeTaskRuns(props.taskId, 20), loadOverrides()])
    runs.value = list
    const targetId = selectRunId || detail.value?.id || list[0]?.id
    if (targetId) await loadRunDetail(targetId)
    if (list.some((item) => item.status === 'running')) ensureRunPolling()
    else stopRunPolling()
  } catch (error) {
    toast.error(extractErrorMessage(error, '加载运行记录失败'))
  } finally {
    loading.value = false
  }
}

async function pollRuns() {
  if (drawerDisposed || !props.open || !props.taskId) {
    stopRunPolling()
    return
  }
  if (runPollInFlight) return
  if (runPollAttempts >= 1200) {
    stopRunPolling()
    return
  }
  runPollAttempts += 1
  runPollInFlight = true
  const controller = new AbortController()
  runPollAbort = controller
  try {
    const list = await fetchOrganizeTaskRuns(props.taskId, 20, controller.signal)
    if (drawerDisposed || !props.open) return
    runs.value = list
    const targetId = detail.value?.id || list[0]?.id
    const targetRun = list.find((item) => item.id === targetId)
    const anyRunning = list.some((item) => item.status === 'running')
    if (targetId) {
      const detailSeqAtStart = detailReqSeq
      const isTargetRunning = targetRun?.status === 'running'
      const pollParams = isTargetRunning && !inspectItemsRequested.value
        ? { include_items: false, log_tail: 20 }
        : undefined
      const nextDetail = await fetchOrganizeRunDetail(props.taskId, targetId, pollParams, controller.signal)
      if (drawerDisposed || !props.open) return
      // 防止切换运行或用户点击「查看明细」后，迟到的轻量轮询把完整明细清回 [] 或把日志截回 20 行
      const currentDetailId = detail.value?.id
      const targetStillMatches = currentDetailId == null || currentDetailId === targetId
      const lightSupersededByInspect = Boolean(pollParams) && inspectItemsRequested.value
      if (targetStillMatches && detailSeqAtStart === detailReqSeq && !lightSupersededByInspect) {
        if (pollParams && nextDetail.status !== 'running') {
          const fullDetail = await fetchOrganizeRunDetail(props.taskId, targetId, undefined, controller.signal)
          if (drawerDisposed || !props.open) return
          if ((detail.value?.id == null || detail.value.id === targetId) && detailSeqAtStart === detailReqSeq) {
            detail.value = fullDetail
          }
        } else {
          detail.value = nextDetail
        }
      }
      // 运行中跳过空转的 /board 请求；仅在脱离 running 终态时一次性拉取 /board + /overrides
      if (!anyRunning && detail.value?.id === targetId && detail.value.status !== 'running') {
        const [nextBoard] = await Promise.all([
          fetchOrganizeRunBoard(props.taskId, targetId, controller.signal).catch(() => null),
          loadOverrides(),
        ])
        if (drawerDisposed || !props.open) return
        if (detail.value?.id === targetId && detailSeqAtStart === detailReqSeq) {
          board.value = nextBoard
        }
      }
    }
    if (!anyRunning && detail.value?.status !== 'running') {
      stopRunPolling()
      emit('changed')
    }
  } catch (e: any) {
    if (drawerDisposed || controller.signal.aborted || e?.code === 'ERR_CANCELED') return
    stopRunPolling()
  } finally {
    if (runPollAbort === controller) runPollAbort = null
    runPollInFlight = false
  }
}

async function handleStopTask() {
  if (!props.taskId) return
  stopping.value = true
  try {
    const res = await stopOrganizeTask(props.taskId)
    if (res.stopped) toast.success(res.message || '已发送停止信号')
    else toast.info(res.message || '当前没有运行中的任务')
    await loadRuns(detail.value?.id ?? null)
  } catch (error) {
    toast.error(extractErrorMessage(error, '停止任务失败'))
  } finally {
    stopping.value = false
  }
}

async function handleApplyNowFromDrawer() {
  if (!props.taskId || applyingNow.value || hasRunning.value) return
  applyingNow.value = true
  try {
    const run = await applyOrganizeTask(props.taskId)
    toast.success(`已发起真实执行 #${run.id}，正在后台运行`)
    await loadRuns(run.id)
    emit('changed')
  } catch (error) {
    toast.error(extractErrorMessage(error, '立即执行失败'))
  } finally {
    applyingNow.value = false
  }
}

function toggleSelect(item: OrganizePlanItem) {
  if (!isSelectable(item)) return
  const id = item.id
  const idx = selectedIds.value.indexOf(id)
  if (idx >= 0) selectedIds.value.splice(idx, 1)
  else selectedIds.value.push(id)
}

function openEditModal(item: OrganizePlanItem) {
  editModal.runId = detail.value?.id ?? null
  editModal.item = item
  editModal.form.media_type = (item.media_type === 'movie' ? 'movie' : 'tv') as MonitorTaskMediaType
  editModal.form.title = item.title || ''
  editModal.form.year = item.year ?? ''
  editModal.form.season = item.season ?? ''
  editModal.form.episode = item.episode ?? ''
  editModal.form.tmdb_id = item.tmdb_id ?? ''
  editModal.form.episodeOrder = editModal.form.media_type === 'tv' ? savedOrder(item) : episodeOrder()
  editModal.form.category = item.category || ''
  editModal.form.skip = item.status === 'skipped'
  editModal.form.locked = true
  editModal.form.note = ''
  editModal.open = true
}

function closeEditModal() {
  if (editModal.saving) return
  editModal.open = false
}

function toOptInt(val: string | number): number | null {
  if (val === '' || val === null || val === undefined) return null
  const n = Number(val)
  return Number.isFinite(n) ? Math.trunc(n) : null
}

async function submitEditOverride() {
  const targetRunId = editModal.runId ?? detail.value?.id ?? null
  if (!props.taskId || !targetRunId || !editModal.item) {
    toast.error('当前运行上下文已失效，请重新打开运行记录')
    return
  }
  editModal.saving = true
  try {
    await overridePlanItem(props.taskId, targetRunId, editModal.item.id, {
      media_type: editModal.form.media_type,
      title: editModal.form.title.trim() || null,
      year: toOptInt(editModal.form.year),
      season: toOptInt(editModal.form.season),
      episode: toOptInt(editModal.form.episode),
      tmdb_id: toOptInt(editModal.form.tmdb_id),
      ...editModal.form.episodeOrder,
      category: editModal.form.category.trim() || null,
      skip: editModal.form.skip,
      locked: editModal.form.locked,
      note: editModal.form.note.trim() || null,
    })
    toast.success('已保存人工校对并重算计划')
    editModal.open = false
    await Promise.all([loadRunDetail(targetRunId), loadOverrides()])
    emit('changed')
  } catch (error) {
    toast.error(extractErrorMessage(error, '保存人工校对失败'))
  } finally {
    editModal.saving = false
  }
}

async function refreshAfterBatch(taskId: number, runId: number) {
  if (!drawerDisposed && props.open && props.taskId === taskId) {
    // 提交期间切换运行时，只更新任务的锁定记录，不跳回原运行。
    if ((loadingRunId.value ?? detail.value?.id) === runId) {
      selectedIds.value = []
      await Promise.all([loadRunDetail(runId), loadOverrides()])
    } else {
      await loadOverrides()
    }
  }
  emit('changed')
}

async function confirmSelected() {
  const taskId = props.taskId
  const targetRunId = detail.value?.id
  if (!canWrite.value || !taskId || !targetRunId || !selectedIds.value.length || batchBusy.value) return
  batchConfirming.value = true
  try {
    const res = await batchOverridePlanItems(taskId, targetRunId, {
      item_ids: [...selectedIds.value],
      locked: true,
      skip: false,
    })
    const plannedCount = res.items.filter(it => it.status === 'planned').length
    const stillNeedsConfirmCount = res.items.filter(it => it.status === 'needs_confirm').length
    if (!res.updated || (!plannedCount && !stillNeedsConfirmCount)) {
      toast.info('没有可批量确认的待处理计划项')
    } else if (!stillNeedsConfirmCount) {
      toast.success(`已批量确认并锁定 ${plannedCount} 条计划项，可点右上角「立即执行」整理`)
    } else if (plannedCount) {
      toast.info(`已确认 ${plannedCount} 条；另有 ${stillNeedsConfirmCount} 条缺少片名/季集信息，仍需点「纠正」补充`)
    } else {
      toast.info(`选中的 ${stillNeedsConfirmCount} 条均缺少片名或季集信息，请先点「纠正」补全后再确认`)
    }
    await refreshAfterBatch(taskId, targetRunId)
  } catch (error) {
    toast.error(extractErrorMessage(error, '批量确认失败'))
  } finally {
    batchConfirming.value = false
  }
}

function openBatchModal() {
  if (!selectedIds.value.length) {
    toast.info('请先勾选至少一条计划项')
    return
  }
  batchModal.runId = detail.value?.id ?? null
  batchModal.form.media_type = ''
  batchModal.form.title = ''
  batchModal.form.year = ''
  batchModal.form.season = ''
  batchModal.form.tmdb_id = ''
  batchModal.form.episodeOrder = episodeOrder()
  batchModal.form.category = ''
  batchModal.form.skip = ''
  batchModal.form.note = ''
  batchModal.open = true
}

function closeBatchModal() {
  if (batchModal.saving) return
  batchModal.open = false
}

async function submitBatchOverride() {
  const taskId = props.taskId
  const targetRunId = batchModal.runId ?? detail.value?.id ?? null
  if (!taskId || !targetRunId || targetRunId !== detail.value?.id || !selectedIds.value.length) {
    toast.error('当前运行上下文已失效，请重新打开运行记录')
    return
  }
  const payload: Record<string, unknown> = { item_ids: [...selectedIds.value], locked: true }
  if (batchModal.form.media_type) payload.media_type = batchModal.form.media_type
  if (batchModal.form.title.trim()) payload.title = batchModal.form.title.trim()
  if (batchModal.form.year !== '') payload.year = toOptInt(batchModal.form.year)
  if (batchModal.form.season !== '') payload.season = toOptInt(batchModal.form.season)
  if (batchModal.form.tmdb_id !== '') payload.tmdb_id = toOptInt(batchModal.form.tmdb_id)
  if (batchModal.form.media_type === 'tv' && Number(batchModal.form.tmdb_id) > 0) {
    Object.assign(payload, batchModal.form.episodeOrder)
  }
  if (batchModal.form.category.trim()) payload.category = batchModal.form.category.trim()
  if (batchModal.form.skip === 'true') payload.skip = true
  if (batchModal.form.skip === 'false') payload.skip = false
  if (batchModal.form.note.trim()) payload.note = batchModal.form.note.trim()

  batchModal.saving = true
  try {
    const res = await batchOverridePlanItems(taskId, targetRunId, payload as any)
    toast.success(`已批量校对 ${res.updated} 条计划项`)
    batchModal.open = false
    await refreshAfterBatch(taskId, targetRunId)
  } catch (error) {
    toast.error(extractErrorMessage(error, '批量校对失败'))
  } finally {
    batchModal.saving = false
  }
}

async function handleUnlockOverride(ov: MonitorOverrideItem) {
  try {
    await deleteTaskOverride(props.taskId, ov.id)
    toast.success('已解除锁定（下次生成计划将恢复自动识别）')
    await loadOverrides()
  } catch (error) {
    toast.error(extractErrorMessage(error, '解除锁定失败'))
  }
}

function reset() {
  stopRunPolling()
  abortDetailRequest()
  detailReqSeq += 1
  runs.value = []
  detail.value = null
  board.value = null
  overrides.value = []
  selectedIds.value = []
  inspectItemsRequested.value = false
  loading.value = false
  loadingRunId.value = null
  editModal.open = false
  editModal.saving = false
  editModal.item = null
  editModal.runId = null
  batchModal.open = false
  batchModal.saving = false
  batchModal.runId = null
  overrideDrawer.open = false
  overrideDrawer.item = null
}

watch(
  () => [props.open, props.taskId, props.selectedRunId] as const,
  ([open, taskId, selectedRunId], previous) => {
    if (!open) {
      reset()
      return
    }
    const taskChanged = previous?.[1] !== taskId
    const selectionChanged = Boolean(selectedRunId) && previous?.[2] !== selectedRunId
    if (!runs.value.length || taskChanged || selectionChanged) {
      if (taskChanged) reset()
      if (selectionChanged) selectedIds.value = []
      void loadRuns(selectedRunId ?? null)
    }
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  drawerDisposed = true
  stopRunPolling()
  abortDetailRequest()
})
</script>

<template>
  <BaseModal
    :open="open"
    :title="`运行记录与校对看板：${taskName}`"
    subtitle="支持看板人工换绑 TMDB / 改季集 / 锁定覆盖（下次试运行或执行自动保留）；运行中可随时安全停止。"
    width="max-w-6xl"
    z-class="z-[82]"
    body-class="space-y-5 px-5 py-4"
    @close="emit('close')"
  >
    <template #header-extra>
      <span v-if="hasRunning" class="pill pill--warning">
        <Loader2 class="h-3 w-3 animate-spin" />
        运行中 · 自动刷新
      </span>
      <Button
        v-if="!hasRunning && canWrite"
        size="sm"
        class="rounded-full bg-amber-600 text-white hover:bg-amber-700"
        :disabled="applyingNow || loading"
        @click="handleApplyNowFromDrawer"
      >
        <Loader2 v-if="applyingNow" class="mr-1 h-3.5 w-3.5 animate-spin" />
        <Zap v-else class="mr-1 h-3.5 w-3.5" />
        {{ applyingNow ? '启动中…' : '立即执行' }}
      </Button>
      <Button
        v-if="hasRunning && canRun"
        variant="outline"
        size="sm"
        class="rounded-full border-[hsl(var(--destructive))]/50 text-[hsl(var(--destructive))]"
        :disabled="stopping"
        @click="handleStopTask"
      >
        <Square class="mr-1 h-3.5 w-3.5" />
        {{ stopping ? '停止中…' : '停止任务' }}
      </Button>
      <Button variant="outline" size="sm" class="rounded-full" :disabled="loading" @click="loadRuns(detail?.id ?? null)">
        <RefreshCw class="mr-1 h-3.5 w-3.5" :class="loading ? 'animate-spin' : ''" />
        刷新
      </Button>
    </template>
          <!-- 运行列表（独立限高滚动 + 吸顶表头 + 水平可滚动防硬裁切） -->
          <div class="space-y-1.5">
            <div v-if="runs.length" class="flex flex-wrap items-center justify-between gap-2 text-[11px] text-[hsl(var(--muted-foreground))]">
              <span>最近运行记录（共 {{ runs.length }} 条，当前显示 {{ visibleRuns.length }} 条）</span>
              <label class="inline-flex cursor-pointer items-center gap-1.5 select-none">
                <input v-model="hideZeroChangeRuns" type="checkbox" class="rounded border-[hsl(var(--border))]" />
                隐藏 0 变更空跑
              </label>
            </div>
            <div class="max-h-56 overflow-auto rounded-lg border border-[hsl(var(--border))]">
              <table class="w-full min-w-[640px] text-xs">
                <thead class="sticky top-0 z-[1] bg-[hsl(var(--muted))]/95 text-left text-[hsl(var(--muted-foreground))] backdrop-blur-sm">
                  <tr>
                    <th class="whitespace-nowrap px-3 py-2 font-medium">ID</th>
                    <th class="whitespace-nowrap px-3 py-2 font-medium">模式</th>
                    <th class="whitespace-nowrap px-3 py-2 font-medium">状态</th>
                    <th class="whitespace-nowrap px-3 py-2 font-medium">触发</th>
                    <th class="whitespace-nowrap px-3 py-2 font-medium">开始时间</th>
                    <th class="whitespace-nowrap px-3 py-2 font-medium">耗时</th>
                    <th class="px-3 py-2 font-medium">消息</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-if="loading && !runs.length">
                    <td colspan="7" class="px-3 py-6">
                      <Skeleton class="h-6 w-full" />
                    </td>
                  </tr>
                  <tr v-else-if="!visibleRuns.length">
                    <td colspan="7" class="px-3 py-8 text-center text-[hsl(var(--muted-foreground))]">
                      {{ runs.length ? '当前已隐藏全部 0 变更空跑记录，取消勾选上方过滤可查看' : '还没有运行记录，先「生成计划」或「执行」一次' }}
                    </td>
                  </tr>
                  <tr
                    v-for="run in visibleRuns"
                    :key="run.id"
                    class="cursor-pointer border-t border-[hsl(var(--border))] transition-colors hover:bg-[hsl(var(--muted))]/40"
                    :class="detail?.id === run.id ? 'bg-[hsl(var(--primary))]/8 font-medium' : ''"
                    @click="loadRunDetail(run.id)"
                  >
                    <td class="whitespace-nowrap px-3 py-2 font-medium">#{{ run.id }}</td>
                    <td class="whitespace-nowrap px-3 py-2">{{ modeText(run.mode) }}</td>
                    <td class="whitespace-nowrap px-3 py-2">
                      <span class="pill" :class="runStatusPill(run.status)">{{ runStatusText(run.status) }}</span>
                    </td>
                    <td class="whitespace-nowrap px-3 py-2">{{ triggerText(run.trigger) }}</td>
                    <td class="whitespace-nowrap px-3 py-2">{{ formatTime(run.started_at) }}</td>
                    <td class="whitespace-nowrap px-3 py-2">{{ formatDuration(run.started_at, run.finished_at) }}</td>
                    <td class="max-w-[320px] truncate px-3 py-2" :title="runSummary(run)">
                      {{ runSummary(run) }}
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>

          <!-- 运行详情 -->
          <div v-if="loadingRunId && !detail" class="space-y-2">
            <Skeleton class="h-6 w-1/3" />
            <Skeleton class="h-24 w-full" />
          </div>

          <template v-else-if="detail && !detailHidden">
            <div class="flex flex-wrap items-center justify-between gap-2 text-sm">
              <div class="flex flex-wrap items-center gap-2">
                <span class="font-semibold">运行 #{{ detail.id }}</span>
                <span class="pill" :class="runStatusPill(detail.status)">{{ runStatusText(detail.status) }}</span>
                <span class="pill pill--muted">{{ modeText(detail.mode) }}</span>
                <span class="text-xs text-[hsl(var(--muted-foreground))]">
                  {{ formatTime(detail.started_at) }} → {{ formatTime(detail.finished_at) }}
                  （{{ formatDuration(detail.started_at, detail.finished_at) }}）
                </span>
              </div>
              <div class="inline-flex gap-1 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/40 p-0.5 text-xs">
                <button
                  type="button"
                  class="inline-flex items-center gap-1 rounded-md px-2.5 py-1"
                  :class="viewMode === 'board' ? 'bg-[hsl(var(--card))] font-medium shadow-sm' : 'text-[hsl(var(--muted-foreground))]'"
                  @click="handleSelectViewMode('board')"
                >
                  <LayoutGrid class="h-3.5 w-3.5" />
                  作品看板
                </button>
                <button
                  type="button"
                  class="inline-flex items-center gap-1 rounded-md px-2.5 py-1"
                  :class="viewMode === 'table' ? 'bg-[hsl(var(--card))] font-medium shadow-sm' : 'text-[hsl(var(--muted-foreground))]'"
                  @click="handleSelectViewMode('table')"
                >
                  <List class="h-3.5 w-3.5" />
                  明细表
                </button>
                <button
                  type="button"
                  class="inline-flex items-center gap-1 rounded-md px-2.5 py-1"
                  :class="viewMode === 'overrides' ? 'bg-[hsl(var(--card))] font-medium shadow-sm' : 'text-[hsl(var(--muted-foreground))]'"
                  @click="handleSelectViewMode('overrides')"
                >
                  <Lock class="h-3.5 w-3.5" />
                  人工锁定 ({{ overrides.length }})
                </button>
              </div>
            </div>

            <!-- 运行中实时进度卡片 -->
            <div
              v-if="isDetailRunning"
              class="space-y-2.5 rounded-xl border border-[hsl(var(--primary))]/35 bg-[hsl(var(--primary))]/5 px-4 py-3 text-xs"
            >
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="flex flex-wrap items-center gap-2">
                  <Loader2 class="h-3.5 w-3.5 animate-spin text-[hsl(var(--primary))]" />
                  <span class="pill pill--primary">{{ progressMeta.label }}</span>
                  <span v-if="progressMeta.total > 0" class="font-medium text-[hsl(var(--foreground))]">
                    {{ progressMeta.done }} / {{ progressMeta.total }}（{{ progressMeta.percent }}%）
                  </span>
                  <span v-else class="text-[hsl(var(--muted-foreground))]">
                    {{ detail.message || '正在处理中…' }}
                  </span>
                </div>
                <span
                  v-if="progressMeta.file"
                  class="max-w-full truncate font-mono text-[11px] text-[hsl(var(--muted-foreground))]"
                  :title="progressMeta.file"
                >
                  当前：{{ progressMeta.file }}
                </span>
              </div>
              <div class="h-2 w-full overflow-hidden rounded-full bg-[hsl(var(--muted))]">
                <div
                  v-if="progressMeta.percent !== null"
                  class="h-full rounded-full bg-[hsl(var(--primary))] transition-all duration-300"
                  :style="{ width: `${progressMeta.percent}%` }"
                />
                <div v-else class="h-full w-2/5 animate-pulse rounded-full bg-[hsl(var(--primary))]/75" />
              </div>
              <pre
                v-if="recentProgressLogs"
                class="max-h-28 overflow-auto rounded-lg border border-[hsl(var(--border))]/70 bg-[hsl(var(--background))]/70 p-2 font-mono text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]"
              >{{ recentProgressLogs }}</pre>
            </div>

            <!-- 预检查告警 -->
            <div
              v-if="board?.precheck?.warnings?.length"
              class="rounded-lg border border-[hsl(35_92%_45%)]/40 bg-[hsl(35_92%_45%)]/10 px-3 py-2 text-xs"
            >
              <div class="flex items-center gap-1.5 font-medium text-[hsl(35_92%_45%)]">
                <AlertTriangle class="h-3.5 w-3.5" />
                质量预检查提醒
              </div>
              <ul class="mt-1 list-disc pl-4 space-y-0.5">
                <li v-for="(w, idx) in board.precheck.warnings" :key="idx">{{ w }}</li>
              </ul>
            </div>

            <div v-if="runError" role="alert" class="rounded-lg bg-rose-500/10 p-3 text-sm text-rose-700 dark:text-rose-300">
              <strong>运行异常</strong> · {{ runError }}
            </div>
            <div v-else class="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-4">
              <div
                v-for="item in statsTiles"
                :key="item.label"
                class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/30 px-3 py-2"
              >
                <div class="text-[11px] text-[hsl(var(--muted-foreground))]">{{ item.label }}</div>
                <div class="mt-0.5 text-sm font-semibold">{{ item.value }}</div>
              </div>
            </div>

            <!-- 筛选栏 + 批量操作 -->
            <div v-if="viewMode !== 'overrides' && planItems.length" class="flex flex-wrap items-center justify-between gap-2">
              <div class="flex flex-wrap items-center gap-1.5 text-xs">
                <button
                  v-for="opt in [
                    { key: 'all', label: `全部 (${planItems.length})` },
                    { key: 'needs_confirm', label: `待确认 (${board?.precheck.needs_confirm ?? 0})` },
                    { key: 'mismatch', label: `疑似错配 (${board?.precheck.mismatch ?? 0})` },
                    { key: 'ambiguous', label: `多版本 (${board?.precheck.ambiguous ?? 0})` },
                    { key: 'unmatched', label: `TMDB 未命中 (${board?.precheck.tmdb_unmatched ?? board?.precheck.unmatched ?? 0})` },
                    { key: 'override', label: `人工锁定 (${board?.precheck.override_count ?? 0})` },
                  ]"
                  :key="opt.key"
                  type="button"
                  class="rounded-full border px-2.5 py-1 transition-colors"
                  :class="
                    filterFlag === opt.key
                      ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary))]/10 font-medium text-[hsl(var(--primary))]'
                      : 'border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--muted))]/40'
                  "
                  @click="filterFlag = opt.key as any"
                >
                  {{ opt.label }}
                </button>
              </div>
              <div v-if="canWrite" class="flex flex-wrap items-center gap-2 text-xs">
                <label v-if="selectableVisibleItems.length" class="inline-flex cursor-pointer items-center gap-1.5 whitespace-nowrap py-1.5 select-none">
                  <input
                    type="checkbox"
                    class="h-3.5 w-3.5 rounded"
                    :checked="allVisibleSelected"
                    :indeterminate="someVisibleSelected"
                    :disabled="batchBusy"
                    @change="toggleItems(selectableVisibleItems)"
                  />
                  全选当前 ({{ selectableVisibleItems.length }})
                </label>
                <span v-if="selectedIds.length" class="text-xs text-[hsl(var(--muted-foreground))]">
                  已选 {{ selectedIds.length }} 项
                </span>
                <Button size="sm" :disabled="!selectedIds.length || batchBusy" @click="confirmSelected">
                  <Loader2 v-if="batchConfirming" class="mr-1 h-3.5 w-3.5 animate-spin" />
                  {{ batchConfirming ? '确认中…' : '批量确认通过' }}
                </Button>
                <Button variant="outline" size="sm" :disabled="!selectedIds.length || batchBusy" @click="openBatchModal">
                  批量换绑 / 改季 / 跳过
                </Button>
              </div>
            </div>

            <!-- 作品看板视图 -->
            <div v-if="viewMode === 'board' && planItems.length" class="space-y-3">
              <div
                v-if="!filteredWorks.length"
                class="rounded-lg border border-[hsl(var(--border))] py-8 text-center text-xs text-[hsl(var(--muted-foreground))]"
              >
                当前筛选条件下没有计划项
              </div>
              <div
                v-for="work in filteredWorks"
                :key="work.work_key"
                class="overflow-hidden rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background))]"
              >
                <div class="flex flex-wrap items-center justify-between gap-2 border-b border-[hsl(var(--border))] bg-[hsl(var(--muted))]/40 px-3 py-2 text-xs">
                  <div class="flex flex-wrap items-center gap-2">
                    <label v-if="canWrite" class="inline-flex cursor-pointer items-center gap-1.5 whitespace-nowrap py-1 select-none" title="全选本作品">
                      <input
                        type="checkbox"
                        class="h-3.5 w-3.5 rounded"
                        :aria-label="`全选本作品：${work.title}`"
                        :checked="allSelected(work.selectableItems)"
                        :indeterminate="partlySelected(work.selectableItems)"
                        :disabled="batchBusy || !work.selectableItems.length"
                        @change="toggleItems(work.selectableItems)"
                      />
                      全选
                    </label>
                    <span class="pill pill--info">{{ mediaTypeText(work.media_type) }}</span>
                    <span class="text-sm font-semibold">{{ work.title }}</span>
                    <span v-if="work.year" class="text-[hsl(var(--muted-foreground))]">({{ work.year }})</span>
                    <span v-if="work.tmdb_id" class="pill pill--muted">TMDB #{{ work.tmdb_id }}</span>
                    <span v-if="work.category" class="pill pill--accent">{{ work.category }}</span>
                    <span v-for="flag in work.quality_flags" :key="flag" class="pill pill--warning">
                      {{ qualityFlagLabel(flag) }}
                    </span>
                  </div>
                  <span class="text-[hsl(var(--muted-foreground))]">{{ work.file_count }} 文件</span>
                </div>
                <div v-for="season in work.seasons" :key="season.season" class="divide-y divide-[hsl(var(--border))]">
                  <div
                    v-if="work.media_type === 'tv'"
                    class="bg-[hsl(var(--muted))]/20 px-3 py-1 text-[11px] font-medium text-[hsl(var(--muted-foreground))]"
                  >
                    {{ season.season === 0 ? 'Season 00（特别篇）' : `Season ${String(season.season).padStart(2, '0')}` }}
                    （{{ season.items.length }} 集）
                  </div>
                  <div
                    v-for="item in season.items"
                    :key="item.id"
                    class="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-xs hover:bg-[hsl(var(--muted))]/20"
                  >
                    <div class="flex min-w-0 flex-1 items-center gap-2">
                      <input
                        v-if="canWrite"
                        type="checkbox"
                        :checked="selectedIdSet.has(item.id)"
                        :disabled="batchBusy || !isSelectable(item)"
                        :title="isSelectable(item) ? undefined : '已执行完成，无需重复校对'"
                        :aria-label="`选择 ${item.origin_name}`"
                        class="h-3.5 w-3.5 rounded"
                        @change="toggleSelect(item)"
                      />
                      <div class="min-w-0 flex-1">
                        <div class="flex flex-wrap items-center gap-1.5">
                          <span class="truncate font-mono" :title="item.origin_name">{{ item.origin_name }}</span>
                          <span class="pill" :class="planStatusPill(item.status)">{{ planStatusText(item.status) }}</span>
                          <span v-if="item.is_override" class="pill pill--primary">
                            <Lock class="h-2.5 w-2.5" />
                            人工锁定
                          </span>
                          <span v-if="item.quality_flag" class="pill pill--warning">
                            {{ qualityFlagLabel(item.quality_flag) }}
                          </span>
                        </div>
                        <div class="mt-0.5 truncate font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
                          → {{ [item.target_dir, item.target_name].filter(Boolean).join(' / ') || '—' }}
                        </div>
                      </div>
                    </div>
                    <div v-if="canWrite && isSelectable(item)" class="flex shrink-0 items-center gap-1">
                      <Button
                        v-if="item.status === 'needs_confirm'"
                        variant="outline"
                        size="sm"
                        class="border-amber-500/45 text-amber-600 hover:bg-amber-500/10 dark:text-amber-300"
                        @click="openIdentifyDrawer(item)"
                      >
                        <Sparkles class="mr-1 h-3 w-3" />
                        纠正
                      </Button>
                      <Button variant="ghost" size="sm" @click="openEditModal(item)">
                        <Pencil class="mr-1 h-3 w-3" />
                        校对
                      </Button>
                    </div>
                  </div>
                </div>
              </div>
            </div>

            <!-- 明细表视图 -->
            <div v-else-if="viewMode === 'table' && planItems.length">
              <div class="max-h-[420px] overflow-auto rounded-lg border border-[hsl(var(--border))]">
                <table class="mp-table-lg w-full text-xs">
                  <thead class="sticky top-0 bg-[hsl(var(--muted))]/80 text-left text-[hsl(var(--muted-foreground))]">
                    <tr>
                      <th v-if="canWrite" class="px-2 py-2">
                        <input
                          type="checkbox"
                          class="h-3.5 w-3.5 rounded"
                          aria-label="全选当前明细"
                          title="全选当前明细"
                          :checked="allVisibleSelected"
                          :indeterminate="someVisibleSelected"
                          :disabled="!selectableVisibleItems.length || batchBusy"
                          @change="toggleItems(selectableVisibleItems)"
                        />
                      </th>
                      <th class="px-3 py-2 font-medium">原文件名</th>
                      <th class="px-3 py-2 font-medium">状态</th>
                      <th class="px-3 py-2 font-medium">标题 / 季集</th>
                      <th class="px-3 py-2 font-medium">分类</th>
                      <th class="px-3 py-2 font-medium">目标</th>
                      <th class="px-3 py-2 font-medium">阶段</th>
                      <th class="px-3 py-2 font-medium">操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="item in filteredItems" :key="item.id" class="border-t border-[hsl(var(--border))]">
                      <td v-if="canWrite" class="px-2 py-1.5">
                        <input
                          type="checkbox"
                          :checked="selectedIdSet.has(item.id)"
                          :disabled="batchBusy || !isSelectable(item)"
                          :title="isSelectable(item) ? undefined : '已执行完成，无需重复校对'"
                          :aria-label="`选择 ${item.origin_name}`"
                          class="h-3.5 w-3.5 rounded"
                          @change="toggleSelect(item)"
                        />
                      </td>
                      <td class="max-w-[220px] truncate px-3 py-1.5 font-mono" :title="item.origin_name">
                        {{ item.origin_name }}
                      </td>
                      <td class="px-3 py-1.5">
                        <span class="pill" :class="planStatusPill(item.status)">{{ planStatusText(item.status) }}</span>
                      </td>
                      <td class="max-w-[180px] truncate px-3 py-1.5">
                        {{ item.title || '—' }}
                        <span v-if="item.season != null || item.episode != null" class="text-[hsl(var(--muted-foreground))]">
                          S{{ String(item.season ?? 0).padStart(2, '0') }}E{{ String(item.episode ?? 0).padStart(2, '0') }}
                        </span>
                      </td>
                      <td class="px-3 py-1.5">{{ item.category || '—' }}</td>
                      <td
                        class="max-w-[240px] truncate px-3 py-1.5 font-mono"
                        :title="[item.target_dir, item.target_name].filter(Boolean).join(' / ')"
                      >
                        {{ [item.target_dir, item.target_name].filter(Boolean).join(' / ') || '—' }}
                      </td>
                      <td class="px-3 py-1.5">{{ stageText(item.identify_stage) }}</td>
                      <td class="px-3 py-1.5">
                        <div v-if="canWrite && isSelectable(item)" class="flex items-center gap-1">
                          <Button
                            v-if="item.status === 'needs_confirm'"
                            variant="outline"
                            size="sm"
                            class="h-7 border-amber-500/45 px-2 text-[11px] text-amber-600 hover:bg-amber-500/10 dark:text-amber-300"
                            @click="openIdentifyDrawer(item)"
                          >
                            <Sparkles class="mr-1 h-3 w-3" />
                            纠正
                          </Button>
                          <Button variant="ghost" size="sm" @click="openEditModal(item)">
                            <Pencil class="h-3 w-3" />
                          </Button>
                        </div>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>

            <!-- 人工锁定列表 -->
            <div v-else-if="viewMode === 'overrides'" class="space-y-2">
              <div
                v-if="!overrides.length"
                class="rounded-lg border border-[hsl(var(--border))] py-8 text-center text-xs text-[hsl(var(--muted-foreground))]"
              >
                当前任务没有人工锁定记录
              </div>
              <div v-else class="overflow-x-auto rounded-lg border border-[hsl(var(--border))]">
                <table class="mp-table w-full text-xs">
                  <thead class="bg-[hsl(var(--muted))]/60 text-left text-[hsl(var(--muted-foreground))]">
                    <tr>
                      <th class="px-3 py-2">原文件</th>
                      <th class="px-3 py-2">锁定结果</th>
                      <th class="px-3 py-2">TMDB</th>
                      <th class="px-3 py-2">备注</th>
                      <th class="px-3 py-2 text-right">操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="ov in overrides" :key="ov.id" class="border-t border-[hsl(var(--border))]">
                      <td class="max-w-[220px] truncate px-3 py-2 font-mono">{{ ov.origin_name || ov.fid }}</td>
                      <td class="px-3 py-2">
                        <span v-if="ov.skip" class="pill pill--muted">人工跳过</span>
                        <span v-else>
                          {{ ov.title || '—' }}
                          <span v-if="ov.year">({{ ov.year }})</span>
                          <span v-if="ov.season != null || ov.episode != null" class="ml-1 font-mono">
                            S{{ String(ov.season ?? 0).padStart(2, '0') }}E{{ String(ov.episode ?? 0).padStart(2, '0') }}
                          </span>
                        </span>
                      </td>
                      <td class="px-3 py-2">{{ ov.tmdb_id ?? '—' }}</td>
                      <td class="px-3 py-2">{{ ov.note || '—' }}</td>
                      <td class="px-3 py-2 text-right">
                        <Button v-if="canWrite" variant="ghost" size="sm" @click="handleUnlockOverride(ov)">
                          <Unlock class="mr-1 h-3 w-3" />
                          解除锁定
                        </Button>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>

            <div v-if="!runError">
              <div class="mb-1.5 flex flex-wrap items-center justify-between gap-2">
                <span class="text-xs font-semibold uppercase tracking-wide text-[hsl(var(--muted-foreground))]">
                  日志
                </span>
                <button
                  v-if="isDetailRunning && !inspectItemsRequested"
                  type="button"
                  class="text-[11px] font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
                  @click="handleInspectRunningItems"
                >
                  运行中仅拉取最近 20 行日志（点击加载完整日志与计划明细）
                </button>
              </div>
              <pre
                class="max-h-60 overflow-auto rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/40 p-3 text-[11px] leading-relaxed"
              >{{ detail.log_text || '（暂无日志）' }}</pre>
            </div>
          </template>

          <div v-else-if="visibleRuns.length" class="py-10 text-center text-sm text-[hsl(var(--muted-foreground))]">
            点上方任意一条运行记录查看详情
          </div>
  </BaseModal>

    <!-- 单条目人工校对弹窗 -->
    <MonitorModal
      :open="editModal.open"
      title="人工校对与锁定"
      :subtitle="editModal.item?.origin_name || ''"
      width="max-w-xl"
      z-class="z-[90]"
      @close="closeEditModal"
    >
      <div class="space-y-3">
        <div class="grid gap-3 sm:grid-cols-2">
          <label class="block">
            <span class="field-label">媒体类型</span>
            <select v-model="editModal.form.media_type" class="field-input">
              <option value="movie">电影</option>
              <option value="tv">剧集</option>
            </select>
          </label>
          <label class="block">
            <span class="field-label">TMDB ID（可选，自动补全详情）</span>
            <Input v-model="editModal.form.tmdb_id" type="number" placeholder="如 66732" />
          </label>
        </div>
        <TmdbEpisodeGroupSelect
          v-if="editModal.open && editModal.form.media_type === 'tv' && Number(editModal.form.tmdb_id) > 0"
          v-model="editModal.form.episodeOrder" :tmdb-id="Number(editModal.form.tmdb_id)"
        />
        <div class="grid gap-3 sm:grid-cols-3">
          <label class="block sm:col-span-2">
            <span class="field-label">标题</span>
            <Input v-model="editModal.form.title" placeholder="作品标题" />
          </label>
          <label class="block">
            <span class="field-label">年份</span>
            <Input v-model="editModal.form.year" type="number" placeholder="2025" />
          </label>
        </div>
        <div v-if="editModal.form.media_type === 'tv'" class="grid gap-3 sm:grid-cols-2">
          <label class="block">
            <span class="field-label">季（0 = 特别篇）</span>
            <Input v-model="editModal.form.season" type="number" min="0" />
          </label>
          <label class="block">
            <span class="field-label">集号</span>
            <Input v-model="editModal.form.episode" type="number" min="0" />
          </label>
        </div>
        <div class="grid gap-3 sm:grid-cols-2">
          <label class="block">
            <span class="field-label">分类名（留空自动匹配）</span>
            <Input v-model="editModal.form.category" placeholder="如 综艺 / 国产剧 / 外语电影" />
          </label>
          <label class="block">
            <span class="field-label">备注</span>
            <Input v-model="editModal.form.note" placeholder="可选校对说明" />
          </label>
        </div>
        <div class="flex items-center gap-6 pt-1">
          <div class="flex items-center gap-2 text-xs">
            <ToggleSwitch v-model="editModal.form.skip" />
            <span>移出计划（跳过不搬移）</span>
          </div>
          <div class="flex items-center gap-2 text-xs">
            <ToggleSwitch v-model="editModal.form.locked" />
            <span>锁定（下次重新计划保持此结果）</span>
          </div>
        </div>
      </div>
      <template #footer>
        <Button variant="outline" size="sm" :disabled="editModal.saving" @click="closeEditModal">取消</Button>
        <Button size="sm" :disabled="editModal.saving" @click="submitEditOverride">
          <Loader2 v-if="editModal.saving" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
          {{ editModal.saving ? '保存中…' : '保存并重算计划' }}
        </Button>
      </template>
    </MonitorModal>

    <!-- 批量人工校对弹窗 -->
    <MonitorModal
      :open="batchModal.open"
      title="批量人工校对"
      :subtitle="`将对已选中的 ${selectedIds.length} 条计划项批量应用并锁定（留空字段保持原值）`"
      width="max-w-lg"
      z-class="z-[90]"
      @close="closeBatchModal"
    >
      <div class="space-y-3">
        <div class="grid gap-3 sm:grid-cols-2">
          <label class="block">
            <span class="field-label">媒体类型</span>
            <select v-model="batchModal.form.media_type" class="field-input">
              <option value="">不修改</option>
              <option value="movie">电影</option>
              <option value="tv">剧集</option>
            </select>
          </label>
          <label class="block">
            <span class="field-label">TMDB ID（批量换绑合并）</span>
            <Input v-model="batchModal.form.tmdb_id" type="number" placeholder="留空不修改" />
          </label>
        </div>
        <TmdbEpisodeGroupSelect
          v-if="batchModal.open && batchModal.form.media_type === 'tv' && Number(batchModal.form.tmdb_id) > 0"
          v-model="batchModal.form.episodeOrder" :tmdb-id="Number(batchModal.form.tmdb_id)"
        />
        <div class="grid gap-3 sm:grid-cols-3">
          <label class="block sm:col-span-2">
            <span class="field-label">统一标题</span>
            <Input v-model="batchModal.form.title" placeholder="留空不修改" />
          </label>
          <label class="block">
            <span class="field-label">统一季（0=特别篇）</span>
            <Input v-model="batchModal.form.season" type="number" min="0" placeholder="留空不修改" />
          </label>
        </div>
        <div class="grid gap-3 sm:grid-cols-2">
          <label class="block">
            <span class="field-label">分类名</span>
            <Input v-model="batchModal.form.category" placeholder="留空不修改" />
          </label>
          <label class="block">
            <span class="field-label">跳过状态</span>
            <select v-model="batchModal.form.skip" class="field-input">
              <option value="">不修改</option>
              <option value="true">批量跳过/移出计划</option>
              <option value="false">恢复参与计划</option>
            </select>
          </label>
        </div>
        <label class="block">
          <span class="field-label">备注</span>
          <Input v-model="batchModal.form.note" placeholder="可选说明" />
        </label>
      </div>
      <template #footer>
        <Button variant="outline" size="sm" :disabled="batchModal.saving" @click="closeBatchModal">取消</Button>
        <Button size="sm" :disabled="batchModal.saving" @click="submitBatchOverride">
          <Loader2 v-if="batchModal.saving" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
          {{ batchModal.saving ? '提交中…' : '应用批量校对' }}
        </Button>
      </template>
    </MonitorModal>

    <IdentifyOverrideDrawer
      :open="overrideDrawer.open"
      :item="overrideDrawer.item"
      :initial-order="overrideDrawer.item ? savedOrder(overrideDrawer.item) : undefined"
      @close="overrideDrawer.open = false"
      @saved="handleIdentifySaved"
    />
</template>
