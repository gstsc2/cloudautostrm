<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  AlertCircle,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  ClipboardList,
  Clock,
  Cloud,
  EyeOff,
  Film,
  FolderOpen,
  HardDrive,
  Layers,
  List,
  Loader2,
  MoreVertical,
  RefreshCw,
  Search,
  Sparkles,
  Trash2,
  Tv,
  Wand2,
  X,
} from 'lucide-vue-next'
import PageHeader from '@/components/ui/page-header/PageHeader.vue'
import PageFrame from '@/components/ui/page-frame/PageFrame.vue'
import { Button } from '@/components/ui/button'
import ManualOrganizeDrawer, { type ManualOrganizeContext } from '@/components/business/organize/ManualOrganizeDrawer.vue'
import ThoroughDeleteDialog, { type ThoroughDeleteTarget } from '@/components/business/organize/ThoroughDeleteDialog.vue'
import OrganizeRunDrawer from '@/components/business/monitor/OrganizeRunDrawer.vue'
import { fetchOrganizeRecords, fetchOrganizeWorkItems, ignoreOrganizeRecords } from '@/api/organizeHub'
import { useAgentDrawer } from '@/composables/useAgentDrawer'
import { useDriveTopologyMode } from '@/composables/useDriveTopologyMode'
import { useRangeSelection } from '@/composables/useRangeSelection'
import { useToast } from '@/composables/useToast'
import { useUiPreferences } from '@/composables/useUiPreferences'
import { TASK_WRITE } from '@/constants/permissions'
import { formatBytes } from '@/lib/capacity'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatTime } from '@/lib/monitorOrganize'
import { useAuthStore } from '@/stores/auth'
import type {
  OrganizeRecordItem,
  OrganizeRecordsCounts,
  OrganizeWorkGroup,
} from '@/types/organizeHub'

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const { toast } = useToast()
const { prefs: uiPrefs, syncedFromServer: uiPrefsSynced, patchPrefs: patchUiPrefs } = useUiPreferences()
const { openDrawer: openAgentDrawer } = useAgentDrawer()
const topology = useDriveTopologyMode()
const showAccountFilter = computed(
  () =>
    accounts.value.length > 0
    && !(topology.isReady.value && topology.mode.value === 'single' && accounts.value.length <= 1 && !filters.account_name),
)

const PREF_KEY = 'cloudautostrm_organize_records_pref_v1'
function loadPref(): { group_by: 'item' | 'work'; page_size: number } {
  try {
    const raw = localStorage.getItem(PREF_KEY)
    if (raw) {
      const p = JSON.parse(raw)
      return {
        group_by: p.group_by === 'work' ? 'work' : 'item',
        page_size: [20, 30, 50, 100].includes(Number(p.page_size)) ? Number(p.page_size) : 30,
      }
    }
  } catch {
    // ignore
  }
  return { group_by: 'item', page_size: 30 }
}

type OrganizeRecordStatusFilter = 'all' | 'success' | 'needs_confirm' | 'failed' | 'skipped' | 'today'
const VALID_RECORD_STATUSES = new Set<OrganizeRecordStatusFilter>([
  'all',
  'success',
  'needs_confirm',
  'failed',
  'skipped',
  'today',
])
function normalizeStatusFilter(raw: unknown): OrganizeRecordStatusFilter {
  const s = String(raw || '').trim()
  return VALID_RECORD_STATUSES.has(s as OrganizeRecordStatusFilter)
    ? (s as OrganizeRecordStatusFilter)
    : 'all'
}

const initPref = loadPref()
const filters = reactive({
  q: '',
  storage: 'all' as 'all' | 'cloud' | 'local',
  account_name: '',
  source: 'all' as 'all' | 'drama' | 'monitor',
  status: normalizeStatusFilter(route.query.status),
  identify_source: 'all' as 'all' | 'ai' | 'ai_hit' | 'ai_miss' | 'tmdb' | 'rule' | 'manual',
  group_by: initPref.group_by as 'item' | 'work',
  page: 1,
  page_size: initPref.page_size,
})

const loading = ref(false)
const total = ref(0)
const accounts = ref<string[]>([])
const counts = ref<OrganizeRecordsCounts>({ all: 0, cloud: 0, local: 0, needs_confirm: 0, failed: 0, today: 0, ai_fallback: 0, ai_hit: 0, ai_miss: 0 })
const items = ref<OrganizeRecordItem[]>([])
const works = ref<OrganizeWorkGroup[]>([])

// 批量选择状态（支持 Shift 区间多选 + Esc 清空）
const { selected: selectedSet, ids: selectedIds, toggle: toggleSelectItem, replace: replaceSelection } =
  useRangeSelection(() => items.value.map(row => row.record_id))
const openMenuId = ref<string | null>(null)

// 抽屉与三档删除弹窗
const organizeDrawerOpen = ref(false)
const organizeContext = ref<ManualOrganizeContext | null>(null)
const deleteDialogOpen = ref(false)
const deleteTarget = ref<ThoroughDeleteTarget | null>(null)
const confirmRunDrawer = reactive({
  open: false,
  taskId: 0,
  taskName: '',
  selectedRunId: null as number | null,
})

function findConfirmableMonitorSample(work: OrganizeWorkGroup): OrganizeRecordItem | null {
  if (!work || Number(work.needs_confirm_count || 0) <= 0) return null
  const samples = work.sample_items || []
  const preferred = samples.find(
    (s) => s.source_kind === 'monitor' && Boolean(s.task_id) && s.status === 'needs_confirm',
  )
  if (preferred) return preferred
  return samples.find((s) => s.source_kind === 'monitor' && Boolean(s.task_id)) || null
}

function openConfirmDrawer(taskId: number, taskName?: string | null, runId?: number | null) {
  openMenuId.value = null
  confirmRunDrawer.taskId = taskId
  confirmRunDrawer.taskName = String(taskName || '').trim() || `任务 #${taskId}`
  confirmRunDrawer.selectedRunId = runId && runId > 0 ? runId : null
  confirmRunDrawer.open = true
}

function openConfirmDrawerForWork(work: OrganizeWorkGroup) {
  const sample = findConfirmableMonitorSample(work)
  if (!sample?.task_id) return
  openConfirmDrawer(sample.task_id, sample.task_name || work.title, sample.run_id)
}

function openConfirmDrawerForRecord(rec: OrganizeRecordItem) {
  if (rec.source_kind !== 'monitor' || !rec.task_id) return
  openConfirmDrawer(rec.task_id, rec.task_name || rec.title, rec.run_id)
}

function closeConfirmDrawer() {
  confirmRunDrawer.open = false
  confirmRunDrawer.selectedRunId = null
  void loadRecords()
}

const totalPages = computed(() => Math.max(1, Math.ceil(total.value / filters.page_size)))
const allOnPageSelected = computed(
  () => items.value.length > 0 && items.value.every((r) => selectedSet.value.has(r.record_id)),
)
const abnormalOnPageCount = computed(
  () => items.value.filter((r) => r.status === 'failed' || r.status === 'needs_confirm').length,
)

function writeLocalPref() {
  try {
    localStorage.setItem(PREF_KEY, JSON.stringify({ group_by: filters.group_by, page_size: filters.page_size }))
  } catch {
    // ignore
  }
}

function persistPref() {
  writeLocalPref()
  void patchUiPrefs({
    organize_view_prefs: {
      group_by: filters.group_by,
      page_size: filters.page_size,
    },
  })
}

let organizeMounted = false
watch(
  () => [uiPrefsSynced.value, uiPrefs.organize_view_prefs] as const,
  ([synced, remote]) => {
    if (!synced || !remote || typeof remote !== 'object') return
    const nextGroup = remote.group_by === 'work' ? 'work' : remote.group_by === 'item' ? 'item' : null
    const rawPageSize = Number(remote.page_size)
    const nextPageSize = [20, 30, 50, 100].includes(rawPageSize) ? rawPageSize : null
    let changed = false
    if (nextGroup && nextGroup !== filters.group_by) {
      filters.group_by = nextGroup
      changed = true
    }
    if (nextPageSize && nextPageSize !== filters.page_size) {
      filters.page_size = nextPageSize
      changed = true
    }
    if (changed) {
      writeLocalPref()
      if (organizeMounted) {
        filters.page = 1
        void loadRecords()
      }
    }
  },
  { immediate: true, deep: true },
)

let searchDebounce: ReturnType<typeof setTimeout> | null = null
let loadSeq = 0
let loadAbort: AbortController | null = null

function isAbortError(err: unknown): boolean {
  const e = err as { code?: string; name?: string } | null | undefined
  return Boolean(e && (e.code === 'ERR_CANCELED' || e.name === 'CanceledError' || e.name === 'AbortError'))
}

function onSearchInput() {
  if (searchDebounce) clearTimeout(searchDebounce)
  searchDebounce = setTimeout(() => {
    searchDebounce = null
    filters.page = 1
    void loadRecords()
  }, 260)
}

function clearSearch() {
  if (searchDebounce) {
    clearTimeout(searchDebounce)
    searchDebounce = null
  }
  filters.q = ''
  filters.page = 1
  void loadRecords()
}

async function loadRecords(manual = false) {
  const seq = ++loadSeq
  if (loadAbort) {
    loadAbort.abort()
    loadAbort = null
  }
  const ctrl = new AbortController()
  loadAbort = ctrl
  loading.value = true
  try {
    const res = await fetchOrganizeRecords(
      {
        q: filters.q.trim() || undefined,
        storage: filters.storage,
        account_name: filters.account_name || undefined,
        source: filters.source,
        status: filters.status,
        identify_source: filters.identify_source,
        group_by: filters.group_by,
        page: filters.page,
        page_size: filters.page_size,
      },
      ctrl.signal,
    )
    if (seq !== loadSeq) return
    total.value = res.total
    counts.value = res.counts
    accounts.value = res.accounts || []
    items.value = res.items || []
    works.value = res.works || []
    replaceSelection()
    openMenuId.value = null
    if (manual === true) toast.success('已刷新')
  } catch (err) {
    if (seq !== loadSeq || isAbortError(err)) return
    toast.error(extractErrorMessage(err, '加载整理记录失败'))
  } finally {
    if (loadAbort === ctrl) loadAbort = null
    if (seq === loadSeq) loading.value = false
  }
}

function setFilterAndReload<K extends keyof typeof filters>(key: K, val: (typeof filters)[K]) {
  filters[key] = val
  filters.page = 1
  if (key === 'group_by' || key === 'page_size') persistPref()
  void loadRecords()
}

function toggleSelectAllPage() {
  if (filters.group_by !== 'item') return
  const allOnPage = items.value.map((r) => r.record_id)
  replaceSelection(allOnPageSelected.value ? [] : allOnPage)
}

function selectFailedOnPage() {
  replaceSelection(items.value
    .filter((r) => r.status === 'failed' || r.status === 'needs_confirm')
    .map((r) => r.record_id))
}

type RecordOrder = Pick<ManualOrganizeContext, 'episode_order_mode' | 'tmdb_episode_group_id'>

function recordOrder(rec: OrganizeRecordItem & RecordOrder & { episode_group_id?: string | null }) {
  return {
    episode_order_mode: rec.episode_order_mode,
    tmdb_episode_group_id: rec.tmdb_episode_group_id ?? rec.episode_group_id,
  }
}

function openManualOrganizeForRecord(rec: OrganizeRecordItem) {
  openMenuId.value = null
  organizeContext.value = {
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
    ...recordOrder(rec),
    category: rec.category,
    plan_item_id: rec.source_kind === 'monitor' ? rec.raw_id : null,
    items: [
      {
        path: rec.status === 'success' ? rec.target_path || rec.origin_path : rec.origin_path,
        origin_path: rec.origin_path || rec.target_path,
        name: rec.status === 'success' ? rec.target_name || rec.origin_name : rec.origin_name,
        origin_name: rec.origin_name,
        fid: rec.fid,
        record_id: rec.record_id,
      },
    ],
  }
  organizeDrawerOpen.value = true
}

const selectedRecords = computed(() => items.value.filter((r) => selectedSet.value.has(r.record_id)))
const selectedAbnormalIds = computed(() =>
  selectedRecords.value
    .filter((r) => r.status === 'failed' || r.status === 'needs_confirm')
    .map((r) => r.record_id),
)
const ignoringId = ref<string | null>(null)
const batchIgnoring = ref(false)
const hasMixedBatchSelection = computed(() => {
  const list = selectedRecords.value
  if (list.length <= 1) return false
  const firstKind = list[0].storage_kind
  const firstAcc = firstKind === 'local' ? '' : (list[0].account_name || '')
  return list.some((r) => r.storage_kind !== firstKind || (r.storage_kind !== 'local' && (r.account_name || '') !== firstAcc))
})
const loadingWorkKey = ref<string | null>(null)

function openBatchManualOrganize(records: OrganizeRecordItem[]) {
  if (!records.length) return
  const first = records[0]
  const firstKind = first.storage_kind
  const firstAcc = firstKind === 'local' ? '' : (first.account_name || '')
  const mixed = records.some(
    (r) => r.storage_kind !== firstKind || (r.storage_kind !== 'local' && (r.account_name || '') !== firstAcc),
  )
  if (mixed) {
    toast.error('批量重整不支持跨网盘账号或云盘与本地混选，请分别勾选同一存储源下的记录')
    return
  }
  organizeContext.value = {
    storage_kind: first.storage_kind,
    storage_label: first.storage_label,
    account_id: first.account_id,
    account_name: first.account_name,
    target_root: first.target_dir,
    media_type: first.media_type,
    title: first.title,
    year: first.year,
    season: first.season,
    tmdb_id: first.tmdb_id,
    ...recordOrder(first),
    category: first.category,
    items: records.map((r) => ({
      path: r.status === 'success' ? r.target_path || r.origin_path : r.origin_path,
      origin_path: r.origin_path || r.target_path,
      name: r.status === 'success' ? r.target_name || r.origin_name : r.origin_name,
      origin_name: r.origin_name,
      fid: r.fid,
      record_id: r.record_id,
    })),
  }
  organizeDrawerOpen.value = true
}

async function reorganizeWork(work: OrganizeWorkGroup) {
  if (!work.work_key || loadingWorkKey.value) return
  loadingWorkKey.value = work.work_key
  try {
    const res = await fetchOrganizeWorkItems(work.work_key, 500)
    const fullItems = res.items?.length ? res.items : work.sample_items
    if (res.truncated) {
      toast.info(`该作品共 ${res.total} 条记录，已载入最新前 ${fullItems.length} 条进入手动整理`)
    }
    openBatchManualOrganize(fullItems)
  } catch (err) {
    toast.error(extractErrorMessage(err, '拉取作品全集记录失败'))
  } finally {
    loadingWorkKey.value = null
  }
}

function handoffToAi(rec: OrganizeRecordItem) {
  openMenuId.value = null
  const prompt = [
    `请帮我诊断并整理这条媒体记录：`,
    `- 存储：${rec.storage_kind === 'local' ? '本地目录' : `云盘账号 ${rec.account_name || rec.storage_label} (${rec.drive_type})`}`,
    `- 原路径：${rec.origin_path || rec.origin_name}`,
    `- 目标路径：${rec.target_path || '未生成'}`,
    `- 当前识别：${rec.title || '未知'} ${rec.tmdb_id ? `(TMDB #${rec.tmdb_id})` : '(未命中 TMDB)'}`,
    rec.reason ? `- 状态说明：${rec.reason}` : '',
    `请先帮我核对正确片名/TMDB ID 和规范命名方案，经我确认后再执行整理。`,
  ]
    .filter(Boolean)
    .join('\n')
  openAgentDrawer(prompt)
}

function openDeleteForIds(ids: string[], title?: string) {
  openMenuId.value = null
  if (!ids.length) return
  deleteTarget.value = { kind: 'records', record_ids: ids, title }
  deleteDialogOpen.value = true
}

async function handleIgnoreRecords(ids: string[], singleId?: string) {
  openMenuId.value = null
  if (!ids.length || ignoringId.value || batchIgnoring.value) return
  if (singleId) ignoringId.value = singleId
  else batchIgnoring.value = true
  try {
    const res = await ignoreOrganizeRecords(ids)
    if (res.ignored > 0) {
      toast.success(`已标记忽略 ${res.ignored} 条异常提醒，未改动任何网盘文件或 STRM`)
      await loadRecords()
    } else {
      toast.info('当前选中记录无需忽略')
    }
  } catch (err) {
    toast.error(extractErrorMessage(err, '标记已忽略失败'))
  } finally {
    ignoringId.value = null
    batchIgnoring.value = false
  }
}

function isMovieMedia(mediaType?: string | null) {
  return String(mediaType || '').toLowerCase() === 'movie'
}

function statusPillClass(st: string) {
  if (st === 'success') return 'bg-emerald-500/12 text-emerald-700 dark:text-emerald-400 ring-1 ring-emerald-500/20'
  if (st === 'needs_confirm') return 'bg-rose-500/12 text-rose-600 dark:text-rose-400 ring-1 ring-rose-500/25'
  if (st === 'failed') return 'bg-amber-500/15 text-amber-700 dark:text-amber-400 ring-1 ring-amber-500/25'
  return 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))] ring-1 ring-[hsl(var(--border))]'
}

function statusDotClass(st: string) {
  if (st === 'success') return 'bg-emerald-500'
  if (st === 'needs_confirm') return 'bg-rose-500'
  if (st === 'failed') return 'bg-amber-500'
  return 'bg-[hsl(var(--muted-foreground)/0.5)]'
}

function statusRailClass(st: string) {
  if (st === 'success') return 'bg-emerald-500/75'
  if (st === 'needs_confirm') return 'bg-rose-500'
  if (st === 'failed') return 'bg-amber-500'
  return 'bg-[hsl(var(--border))]'
}

function workRailClass(w: OrganizeWorkGroup) {
  if (w.needs_confirm_count > 0) return 'bg-rose-500'
  if (w.failed_count > 0) return 'bg-amber-500'
  return 'bg-emerald-500/75'
}

function statusText(st: string, rawStatus?: string) {
  const raw = String(rawStatus || '').trim().toLowerCase()
  if (raw === 'ignored') return '已忽略'
  if (raw === 'resolved') return '已解决'
  if (st === 'success') return '已整理'
  if (st === 'needs_confirm') return '待确认'
  if (st === 'failed') return '失败'
  return '已跳过'
}

function identifySourceText(src?: string | null) {
  if (src === 'ai_hit') return 'AI 救回'
  if (src === 'ai_miss') return 'AI 未命中'
  if (src === 'manual') return '手动'
  if (src === 'tmdb') return 'TMDB'
  return '规则'
}

function identifySourcePillClass(src?: string | null) {
  if (src === 'ai_hit') return 'border-violet-500/30 bg-violet-500/12 text-violet-700 dark:text-violet-300'
  if (src === 'ai_miss') return 'border-amber-500/30 bg-amber-500/12 text-amber-700 dark:text-amber-300'
  if (src === 'manual') return 'border-emerald-500/30 bg-emerald-500/12 text-emerald-700 dark:text-emerald-300'
  if (src === 'tmdb') return 'border-sky-500/25 bg-sky-500/10 text-sky-700 dark:text-sky-300'
  return 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.55)] text-[hsl(var(--muted-foreground))]'
}

function formatEpisodeTag(season: number | null, episode: number | null) {
  if (season === null || episode === null) return ''
  return `S${String(season).padStart(2, '0')}E${String(episode).padStart(2, '0')}`
}

function handleGlobalKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape') {
    openMenuId.value = null
    if (selectedIds.value.length > 0 && !organizeDrawerOpen.value && !deleteDialogOpen.value) {
      replaceSelection()
    }
  }
}

function handleGlobalClick(e: MouseEvent) {
  if (!openMenuId.value) return
  const target = e.target as HTMLElement | null
  if (!target?.closest('[data-record-menu]')) {
    openMenuId.value = null
  }
}

watch(
  () => route.query.status,
  (val) => {
    const nextStatus = normalizeStatusFilter(val)
    if (nextStatus !== filters.status || filters.page !== 1) {
      filters.status = nextStatus
      filters.page = 1
      void loadRecords()
    }
  },
)

onMounted(() => {
  organizeMounted = true
  void loadRecords()
  window.addEventListener('keydown', handleGlobalKeydown)
  window.addEventListener('click', handleGlobalClick)
})

onBeforeUnmount(() => {
  organizeMounted = false
  window.removeEventListener('keydown', handleGlobalKeydown)
  window.removeEventListener('click', handleGlobalClick)
  if (searchDebounce) {
    clearTimeout(searchDebounce)
    searchDebounce = null
  }
  if (loadAbort) {
    loadAbort.abort()
    loadAbort = null
  }
})
</script>

<template>
  <div class="min-h-full">
    <PageHeader
      title="整理记录"
      subtitle="跳过、失败、待确认或无法确认由本次整理写入的记录，只能单独清理记录，不会删除本地正片。"
      :icon="ClipboardList"
    >
      <template #actions>
        <div class="flex flex-wrap items-center gap-2">
          <Button variant="outline" size="sm" :disabled="loading" @click="loadRecords(true)">
            <RefreshCw class="mr-1.5 h-3.5 w-3.5" :class="{ 'animate-spin': loading }" />
            刷新
          </Button>
        </div>
      </template>
    </PageHeader>

    <div class="mx-auto w-full max-w-[1360px] px-4 py-5 sm:px-6">
      <PageFrame>
      <div class="space-y-4">
      <!-- 顶部筛选与工具栏 -->
      <div class="glass-card p-3.5 sm:p-4 space-y-3">
        <div class="flex flex-wrap items-center gap-2.5">
          <!-- 搜索框（支持 * / ? 通配符） -->
          <div class="relative min-w-[220px] flex-1">
            <Search class="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[hsl(var(--muted-foreground))]" />
            <input
              v-model="filters.q"
              type="text"
              placeholder="搜片名、文件名或路径（支持 * 和 ? 通配符，如 *后会友期*）"
              class="h-9 w-full rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] pl-9 pr-8 text-xs text-[hsl(var(--foreground))] placeholder:text-[hsl(var(--muted-foreground))] focus:border-[hsl(var(--primary))] focus:outline-none"
              @input="onSearchInput"
            />
            <button
              v-if="filters.q"
              type="button"
              class="absolute right-2.5 top-1/2 -translate-y-1/2 text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
              @click="clearSearch"
            >
              <X class="h-3.5 w-3.5" />
            </button>
          </div>

          <!-- 云盘 / 本地分栏 -->
          <div class="inline-flex rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.4)] p-0.5 text-xs">
            <button
              type="button"
              class="rounded-lg px-2.5 py-1.5 font-medium transition cursor-pointer"
              :class="filters.storage === 'all' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
              @click="setFilterAndReload('storage', 'all')"
            >
              全部 ({{ counts.all }})
            </button>
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-lg px-2.5 py-1.5 font-medium transition cursor-pointer"
              :class="filters.storage === 'cloud' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
              @click="setFilterAndReload('storage', 'cloud')"
            >
              <Cloud class="h-3.5 w-3.5" />
              云盘 ({{ counts.cloud }})
            </button>
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-lg px-2.5 py-1.5 font-medium transition cursor-pointer"
              :class="filters.storage === 'local' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
              @click="setFilterAndReload('storage', 'local')"
            >
              <HardDrive class="h-3.5 w-3.5" />
              本地 ({{ counts.local }})
            </button>
          </div>

          <!-- 账号 & 来源筛选 -->
          <select
            v-if="showAccountFilter"
            v-model="filters.account_name"
            class="h-9 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 text-xs"
            @change="setFilterAndReload('account_name', filters.account_name)"
          >
            <option value="">全部账号</option>
            <option v-for="acc in accounts" :key="acc" :value="acc">{{ acc }}</option>
          </select>

          <select
            v-model="filters.source"
            class="h-9 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 text-xs"
            @change="setFilterAndReload('source', filters.source)"
          >
            <option value="all">全部来源</option>
            <option value="monitor">监控整理</option>
            <option value="drama">追剧转存</option>
          </select>

          <!-- 单条平铺 | 按作品分组 -->
          <div class="inline-flex rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.4)] p-0.5 text-xs">
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-lg px-2.5 py-1.5 font-medium transition cursor-pointer"
              :class="filters.group_by === 'item' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
              @click="setFilterAndReload('group_by', 'item')"
            >
              <List class="h-3.5 w-3.5" />
              单条
            </button>
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-lg px-2.5 py-1.5 font-medium transition cursor-pointer"
              :class="filters.group_by === 'work' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
              @click="setFilterAndReload('group_by', 'work')"
            >
              <Layers class="h-3.5 w-3.5" />
              按作品
            </button>
          </div>
        </div>

        <!-- 状态快筛胶囊 -->
        <div class="flex flex-wrap items-center justify-between gap-2 pt-0.5">
          <div class="flex flex-wrap items-center gap-1.5 text-xs">
            <button
              v-for="chip in [
                { key: 'all', label: '全部状态', badge: 0 },
                { key: 'needs_confirm', label: '待确认', badge: counts.needs_confirm, alert: true },
                { key: 'failed', label: '失败', badge: counts.failed, alert: true },
                { key: 'skipped', label: '已跳过', badge: counts.skipped || 0 },
                { key: 'success', label: '成功', badge: 0 },
                { key: 'today', label: '今天', badge: counts.today },
              ]"
              :key="chip.key"
              type="button"
              class="inline-flex items-center gap-1.5 rounded-full border px-3 py-1 font-medium transition cursor-pointer"
              :class="
                filters.status === chip.key
                  ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.12)] text-[hsl(var(--primary))] font-semibold shadow-2xs'
                  : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] text-[hsl(var(--muted-foreground))] hover:border-[hsl(var(--foreground)/0.25)] hover:text-[hsl(var(--foreground))]'
              "
              @click="setFilterAndReload('status', chip.key as any)"
            >
              <span>{{ chip.label }}</span>
              <span
                v-if="chip.badge > 0"
                class="rounded-full px-1.5 py-0.2 text-[10px] font-semibold"
                :class="chip.alert ? 'bg-rose-500 text-white' : 'bg-[hsl(var(--muted))] text-[hsl(var(--foreground))]'"
              >
                {{ chip.badge }}
              </span>
            </button>

            <button
              type="button"
              class="inline-flex items-center gap-1.5 rounded-full border px-3 py-1 font-medium transition cursor-pointer"
              :class="
                filters.identify_source === 'ai'
                  ? 'border-violet-500 bg-violet-500/15 text-violet-700 dark:text-violet-300 font-semibold shadow-2xs'
                  : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] text-[hsl(var(--muted-foreground))] hover:border-violet-500/40 hover:text-violet-600 dark:hover:text-violet-300'
              "
              title="查看曾尝试用 AI 识别的整理记录"
              @click="setFilterAndReload('identify_source', filters.identify_source === 'ai' ? 'all' : 'ai')"
            >
              <Sparkles class="h-3 w-3" />
              <span>仅看 AI 参与识别</span>
              <span
                v-if="(counts.ai_fallback || 0) > 0"
                class="rounded-full bg-violet-500/20 px-1.5 py-0.2 text-[10px] font-semibold text-violet-700 dark:text-violet-200"
              >
                {{ counts.ai_fallback }}
              </span>
            </button>
          </div>

          <div v-if="total > 0" class="text-[11px] text-[hsl(var(--muted-foreground))]">
            共 <span class="font-semibold text-[hsl(var(--foreground))]">{{ total }}</span> {{ filters.group_by === 'work' ? '部作品' : '条记录' }}
          </div>
        </div>
      </div>

      <!-- Loading -->
      <div v-if="loading" class="flex items-center justify-center py-20 text-xs text-[hsl(var(--muted-foreground))]">
        <Loader2 class="mr-2 h-4 w-4 animate-spin" />
        加载整理记录中...
      </div>

      <!-- Empty -->
      <div
        v-else-if="(filters.group_by === 'item' && !items.length) || (filters.group_by === 'work' && !works.length)"
        class="glass-card py-20 px-4 text-center space-y-2.5"
      >
        <CheckCircle2 class="mx-auto h-9 w-9 text-[hsl(var(--muted-foreground)/0.45)]" />
        <div class="text-sm font-medium text-[hsl(var(--foreground))]">当前筛选下暂无整理记录</div>
        <p class="mx-auto max-w-md text-xs text-[hsl(var(--muted-foreground))]">
          追剧转存与目录监控整理的新记录会自动汇总到此总账；您也可以前往「文件管理」手动整理任意文件。
        </p>
        <div class="pt-1 flex flex-wrap items-center justify-center gap-2">
          <Button size="sm" @click="router.push('/organize/files')">前往文件管理整理</Button>
          <Button size="sm" variant="outline" @click="router.push('/organize/directories')">配置监控整理</Button>
        </div>
      </div>

      <!-- 模式 A：按作品分组视图（呼吸感独立卡片） -->
      <div v-else-if="filters.group_by === 'work'" class="grid gap-4 md:grid-cols-2">
        <div
          v-for="w in works"
          :key="w.work_key"
          class="group relative overflow-hidden rounded-2xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--card))] p-4 pl-5 shadow-xs transition-all duration-150 hover:border-[hsl(var(--primary)/0.38)] hover:shadow-md"
        >
          <!-- 左侧状态色条 -->
          <div class="absolute inset-y-3.5 left-0 w-1 rounded-r-full" :class="workRailClass(w)" />

          <div class="flex flex-wrap items-start justify-between gap-3">
            <div class="flex min-w-[min(12.5rem,100%)] flex-1 items-start gap-3">
              <!-- 媒体类型图标徽章 -->
              <div
                class="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl border"
                :class="
                  isMovieMedia(w.media_type)
                    ? 'border-violet-500/20 bg-violet-500/10 text-violet-600 dark:text-violet-400'
                    : 'border-sky-500/20 bg-sky-500/10 text-sky-600 dark:text-sky-400'
                "
              >
                <Film v-if="isMovieMedia(w.media_type)" class="h-4.5 w-4.5" />
                <Tv v-else class="h-4.5 w-4.5" />
              </div>

              <div class="min-w-0">
                <div class="flex flex-wrap items-center gap-1.5">
                  <span class="text-[14px] font-semibold tracking-tight text-[hsl(var(--foreground))]">{{ w.title }}</span>
                  <span v-if="w.year" class="text-xs text-[hsl(var(--muted-foreground))]">({{ w.year }})</span>
                  <span
                    v-if="w.tmdb_id"
                    class="rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.45)] px-1.5 py-0.5 font-mono text-[10.5px] text-[hsl(var(--muted-foreground))]"
                  >
                    TMDB #{{ w.tmdb_id }}
                  </span>
                </div>

                <div class="mt-1.5 flex flex-wrap items-center gap-1.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                  <span class="inline-flex items-center gap-1 rounded-full bg-[hsl(var(--muted)/0.75)] px-2 py-0.5 font-medium text-[hsl(var(--foreground)/0.85)]">
                    <Cloud v-if="w.storage_kind === 'cloud'" class="h-3 w-3 text-sky-500" />
                    <HardDrive v-else class="h-3 w-3 text-emerald-500" />
                    {{ w.storage_label }}
                  </span>
                  <span class="rounded-full bg-[hsl(var(--muted)/0.5)] px-2 py-0.5">共 {{ w.item_count }} 条记录</span>
                  <span v-if="w.total_size > 0">{{ formatBytes(w.total_size) }}</span>
                  <span v-if="w.needs_confirm_count > 0" class="rounded-full bg-rose-500/12 px-2 py-0.5 font-medium text-rose-600 dark:text-rose-400">
                    待确认 {{ w.needs_confirm_count }}
                  </span>
                  <span v-if="w.failed_count > 0" class="rounded-full bg-amber-500/15 px-2 py-0.5 font-medium text-amber-700 dark:text-amber-400">
                    失败 {{ w.failed_count }}
                  </span>
                  <span v-if="(w.ai_hit_count || 0) > 0" class="inline-flex items-center gap-0.5 rounded-full border border-violet-500/30 bg-violet-500/12 px-2 py-0.5 font-medium text-violet-700 dark:text-violet-300">
                    <Sparkles class="h-2.5 w-2.5" />
                    AI 救回 {{ w.ai_hit_count }}
                  </span>
                  <span v-if="(w.ai_miss_count || 0) > 0" class="rounded-full border border-amber-500/30 bg-amber-500/12 px-2 py-0.5 font-medium text-amber-700 dark:text-amber-300">
                    AI 未命中 {{ w.ai_miss_count }}
                  </span>
                </div>
              </div>
            </div>

            <div v-if="canWrite" class="flex shrink-0 flex-wrap items-center gap-1.5">
              <Button
                v-if="findConfirmableMonitorSample(w)"
                variant="outline"
                size="sm"
                data-testid="work-direct-confirm-btn"
                class="h-7.5 rounded-xl border-[#E5B869]/65 bg-[#E5B869]/18 px-2.5 text-xs font-medium text-amber-900 hover:border-[#E5B869] hover:bg-[#E5B869]/28 dark:text-[#E5B869]"
                @click="openConfirmDrawerForWork(w)"
              >
                <CheckCircle2 class="mr-1 h-3 w-3" />
                去校对确认
              </Button>
              <Button
                variant="outline"
                size="sm"
                class="h-7.5 rounded-xl px-2.5 text-xs"
                :disabled="loadingWorkKey === w.work_key"
                @click="reorganizeWork(w)"
              >
                <Loader2 v-if="loadingWorkKey === w.work_key" class="mr-1 h-3 w-3 animate-spin" />
                <Wand2 v-else class="mr-1 h-3 w-3" />
                整部重整
              </Button>
              <Button
                variant="outline"
                size="sm"
                class="h-7.5 rounded-xl px-2.5 text-xs text-rose-500 hover:border-rose-500/40 hover:bg-rose-500/10 hover:text-rose-600"
                @click="openDeleteForIds(w.record_ids, w.title)"
              >
                <Trash2 class="mr-1 h-3 w-3" />
                查看删除范围
              </Button>
            </div>
          </div>

          <div
            class="mt-3 flex items-center gap-2 rounded-xl border border-[hsl(var(--border)/0.55)] bg-[hsl(var(--muted)/0.3)] px-3 py-2 font-mono text-[11px] text-[hsl(var(--foreground)/0.82)]"
            :title="w.target_dir || '/'"
          >
            <FolderOpen class="h-3.5 w-3.5 shrink-0 text-[hsl(var(--muted-foreground))]" />
            <span class="truncate">{{ w.target_dir || '/' }}</span>
          </div>

          <div class="mt-2.5 flex items-center justify-between text-[11px] text-[hsl(var(--muted-foreground))]">
            <span>来源：{{ w.source_labels.join(' / ') }}</span>
            <span class="inline-flex items-center gap-1">
              <Clock class="h-3 w-3 opacity-70" />
              {{ w.latest_at ? formatTime(w.latest_at) : '-' }}
            </span>
          </div>
        </div>
      </div>

      <!-- 模式 B：单条记录独立卡片流（桌面 + 移动统一呼吸感设计） -->
      <div v-else class="space-y-3">
        <!-- 轻量批量勾选控制条 -->
        <div class="flex flex-wrap items-center justify-between gap-2 px-1 text-xs text-[hsl(var(--muted-foreground))]">
          <div class="flex flex-wrap items-center gap-3">
            <label class="inline-flex items-center gap-2 font-medium text-[hsl(var(--foreground)/0.85)] cursor-pointer select-none">
              <input
                type="checkbox"
                class="h-3.5 w-3.5 rounded accent-[hsl(var(--primary))] cursor-pointer"
                :checked="allOnPageSelected"
                @change="toggleSelectAllPage"
              />
              <span>全选本页</span>
              <span v-if="selectedIds.length > 0" class="rounded-full bg-[hsl(var(--primary)/0.14)] px-2 py-0.5 text-[10.5px] font-semibold text-[hsl(var(--primary))]">
                已选 {{ selectedIds.length }} / {{ items.length }}
              </span>
            </label>

            <button
              v-if="abnormalOnPageCount > 0"
              type="button"
              class="rounded-full border border-rose-500/25 bg-rose-500/8 px-2.5 py-0.5 text-[11px] font-medium text-rose-600 transition hover:bg-rose-500/15 dark:text-rose-400 cursor-pointer"
              @click="selectFailedOnPage"
            >
              仅选异常 ({{ abnormalOnPageCount }})
            </button>
            <span class="hidden text-[11px] text-[hsl(var(--muted-foreground)/0.75)] sm:inline">按住 Shift 可区间连选 · Esc 清空</span>
          </div>

          <div class="text-[11px]">
            第 {{ filters.page }} / {{ totalPages }} 页
          </div>
        </div>

        <!-- 独立记录卡片列表（v2.39.13 拍板预设 A：紧凑双行条带卡片 · 约 74px/条 · 一屏 8~9 条） -->
        <div class="space-y-2">
          <article
            v-for="rec in items"
            :key="rec.record_id"
            class="group relative rounded-xl border bg-[hsl(var(--card))] px-3.5 py-2.5 pl-4.5 shadow-2xs transition-all duration-150"
            :class="
              selectedSet.has(rec.record_id)
                ? 'border-[hsl(var(--primary)/0.6)] bg-[hsl(var(--primary)/0.04)] ring-1 ring-[hsl(var(--primary)/0.22)] shadow-xs'
                : 'border-[hsl(var(--border)/0.85)] hover:border-[hsl(var(--primary)/0.38)] hover:shadow-sm'
            "
          >
            <!-- 左侧状态指示竖条 -->
            <div class="absolute inset-y-2.5 left-0 w-1 rounded-r-full transition-opacity" :class="statusRailClass(rec.status)" />

            <!-- 第 1 行：复选框 + 影视图标 + 片名/年份/季集/#TMDB · 存储与来源/分类 + 右侧状态/时间/操作 -->
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="flex min-w-0 flex-1 items-center gap-2.5">
                <input
                  type="checkbox"
                  class="h-3.5 w-3.5 shrink-0 rounded accent-[hsl(var(--primary))] cursor-pointer"
                  :checked="selectedSet.has(rec.record_id)"
                  @click="toggleSelectItem(rec.record_id, $event)"
                />

                <div
                  class="hidden h-7 w-7 shrink-0 items-center justify-center rounded-lg border sm:flex"
                  :class="
                    isMovieMedia(rec.media_type)
                      ? 'border-violet-500/20 bg-violet-500/10 text-violet-600 dark:text-violet-400'
                      : 'border-sky-500/20 bg-sky-500/10 text-sky-600 dark:text-sky-400'
                  "
                >
                  <Film v-if="isMovieMedia(rec.media_type)" class="h-3.5 w-3.5" />
                  <Tv v-else class="h-3.5 w-3.5" />
                </div>

                <div class="flex min-w-0 flex-wrap items-center gap-x-1.5 gap-y-1 text-xs">
                  <h3 class="text-[13.5px] font-semibold tracking-tight text-[hsl(var(--foreground))]">
                    {{ rec.title }}
                  </h3>
                  <span v-if="rec.year" class="text-[11.5px] text-[hsl(var(--muted-foreground))]">({{ rec.year }})</span>
                  <span
                    v-if="formatEpisodeTag(rec.season, rec.episode)"
                    class="rounded-md bg-[hsl(var(--primary)/0.12)] px-1.5 py-0.5 font-mono text-[11px] font-semibold text-[hsl(var(--primary))]"
                  >
                    {{ formatEpisodeTag(rec.season, rec.episode) }}
                  </span>
                  <span
                    v-if="rec.tmdb_id"
                    class="font-mono text-[11px] text-[hsl(var(--muted-foreground))]"
                  >
                    #{{ rec.tmdb_id }}
                  </span>
                  <span class="hidden text-[hsl(var(--muted-foreground)/0.5)] sm:inline">·</span>
                  <span class="inline-flex items-center gap-1 rounded-full bg-[hsl(var(--muted)/0.75)] px-2 py-0.5 text-[11px] font-medium text-[hsl(var(--foreground)/0.88)]">
                    <Cloud v-if="rec.storage_kind === 'cloud'" class="h-3 w-3 text-sky-500" />
                    <HardDrive v-else class="h-3 w-3 text-emerald-500" />
                    {{ rec.storage_label }}
                  </span>
                  <span class="hidden text-[11px] text-[hsl(var(--muted-foreground))] sm:inline">
                    {{ rec.source_label }}<template v-if="rec.category && rec.category !== rec.source_label"> · {{ rec.category }}</template><template v-if="rec.file_size > 0"> · {{ formatBytes(rec.file_size) }}</template>
                  </span>
                </div>
              </div>

              <!-- 右侧：来源标签 + 状态徽章（悬停可看正常 TMDB 匹配明细） + 时间 + 紧凑操作组 -->
              <div class="flex shrink-0 items-center gap-1.5">
                <span
                  class="inline-flex items-center gap-0.5 rounded-full border px-2 py-0.5 text-[10.5px] font-medium"
                  :class="identifySourcePillClass(rec.identify_source)"
                  :title="rec.reason || `识别来源：${identifySourceText(rec.identify_source)}`"
                >
                  <Sparkles v-if="rec.identify_source === 'ai_hit'" class="h-2.5 w-2.5" />
                  {{ identifySourceText(rec.identify_source) }}
                </span>

                <span
                  class="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium"
                  :class="[statusPillClass(rec.status), rec.reason ? 'cursor-help' : '']"
                  :title="rec.reason || statusText(rec.status, rec.raw_status)"
                >
                  <span class="h-1.5 w-1.5 rounded-full" :class="statusDotClass(rec.status)" />
                  {{ statusText(rec.status, rec.raw_status) }}
                </span>

                <span class="hidden items-center gap-1 text-[11px] tabular-nums text-[hsl(var(--muted-foreground))] lg:inline-flex">
                  <Clock class="h-3 w-3 opacity-65" />
                  {{ rec.created_at ? formatTime(rec.created_at) : '-' }}
                </span>

                <div class="hidden shrink-0 items-center gap-1 md:flex">
                  <button
                    v-if="canWrite && rec.status === 'needs_confirm' && rec.source_kind === 'monitor' && rec.task_id"
                    type="button"
                    data-testid="record-direct-confirm-btn"
                    class="inline-flex h-7 items-center gap-1 rounded-lg border border-[#E5B869]/65 bg-[#E5B869]/18 px-2 text-[11px] font-medium text-amber-900 transition hover:border-[#E5B869] hover:bg-[#E5B869]/28 dark:text-[#E5B869] cursor-pointer"
                    @click="openConfirmDrawerForRecord(rec)"
                  >
                    <CheckCircle2 class="h-3 w-3" />
                    <span>去校对确认</span>
                  </button>
                  <button
                    type="button"
                    class="inline-flex h-7 items-center gap-1 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2 text-[11px] font-medium text-[hsl(var(--foreground)/0.9)] transition hover:border-[hsl(var(--primary)/0.45)] hover:bg-[hsl(var(--primary)/0.08)] hover:text-[hsl(var(--primary))] cursor-pointer"
                    title="交给 AI 助手诊断整理"
                    @click="handoffToAi(rec)"
                  >
                    <Sparkles class="h-3 w-3 text-[hsl(var(--primary))]" />
                    <span>AI</span>
                  </button>
                  <button
                    v-if="canWrite"
                    type="button"
                    class="inline-flex h-7 items-center gap-1 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2 text-[11px] font-medium text-[hsl(var(--foreground)/0.9)] transition hover:border-[hsl(var(--foreground)/0.3)] hover:bg-[hsl(var(--accent))] cursor-pointer"
                    @click="openManualOrganizeForRecord(rec)"
                  >
                    <Wand2 class="h-3 w-3" />
                    <span>重整</span>
                  </button>
                  <button
                    v-if="canWrite && (rec.status === 'failed' || rec.status === 'needs_confirm')"
                    type="button"
                    data-testid="record-ignore-btn"
                    class="inline-flex h-7 items-center gap-1 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2 text-[11px] font-medium text-[hsl(var(--muted-foreground))] transition hover:border-[hsl(var(--foreground)/0.3)] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] cursor-pointer disabled:opacity-50"
                    title="仅消除此条异常红点提示，不会改动任何网盘文件或 STRM"
                    :disabled="ignoringId === rec.record_id"
                    @click="handleIgnoreRecords([rec.record_id], rec.record_id)"
                  >
                    <Loader2 v-if="ignoringId === rec.record_id" class="h-3 w-3 animate-spin" />
                    <EyeOff v-else class="h-3 w-3" />
                    <span>标记已忽略</span>
                  </button>
                  <button
                    v-if="canWrite"
                    type="button"
                    class="inline-flex h-7 items-center gap-1 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2 text-[11px] font-medium text-rose-500 transition hover:border-rose-500/40 hover:bg-rose-500/10 hover:text-rose-600 cursor-pointer"
                    @click="openDeleteForIds([rec.record_id], rec.title)"
                  >
                    <Trash2 class="h-3 w-3" />
                    <span>{{ rec.status === 'success' ? '查看删除范围' : '只删记录' }}</span>
                  </button>
                </div>

                <!-- 移动端更多菜单 -->
                <div class="relative shrink-0 md:hidden" data-record-menu>
                  <button
                    type="button"
                    class="inline-flex h-8 w-8 items-center justify-center rounded-lg border border-transparent text-[hsl(var(--muted-foreground))] hover:border-[hsl(var(--border))] hover:bg-[hsl(var(--accent))]"
                    @click.stop="openMenuId = openMenuId === rec.record_id ? null : rec.record_id"
                  >
                    <MoreVertical class="h-4 w-4" />
                  </button>
                  <div
                    v-if="openMenuId === rec.record_id"
                    class="absolute right-0 top-8 z-20 w-40 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-1.5 shadow-xl text-xs"
                  >
                    <button
                      v-if="canWrite && rec.status === 'needs_confirm' && rec.source_kind === 'monitor' && rec.task_id"
                      type="button"
                      data-testid="record-mobile-direct-confirm-btn"
                      class="flex w-full items-center gap-2 rounded-lg px-2.5 py-2 font-medium text-amber-800 hover:bg-[#E5B869]/18 dark:text-[#E5B869]"
                      @click="openConfirmDrawerForRecord(rec)"
                    >
                      <CheckCircle2 class="h-3.5 w-3.5" />
                      去校对确认
                    </button>
                    <button type="button" class="flex w-full items-center gap-2 rounded-lg px-2.5 py-2 hover:bg-[hsl(var(--accent))]" @click="handoffToAi(rec)">
                      <Sparkles class="h-3.5 w-3.5 text-[hsl(var(--primary))]" />
                      AI 助手整理
                    </button>
                    <button v-if="canWrite" type="button" class="flex w-full items-center gap-2 rounded-lg px-2.5 py-2 hover:bg-[hsl(var(--accent))]" @click="openManualOrganizeForRecord(rec)">
                      <Wand2 class="h-3.5 w-3.5" />
                      重新整理
                    </button>
                    <button
                      v-if="canWrite && (rec.status === 'failed' || rec.status === 'needs_confirm')"
                      type="button"
                      data-testid="record-mobile-ignore-btn"
                      class="flex w-full items-center gap-2 rounded-lg px-2.5 py-2 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))]"
                      @click="handleIgnoreRecords([rec.record_id], rec.record_id)"
                    >
                      <EyeOff class="h-3.5 w-3.5" />
                      标记已忽略
                    </button>
                    <button v-if="canWrite" type="button" class="flex w-full items-center gap-2 rounded-lg px-2.5 py-2 text-rose-500 hover:bg-rose-500/10" @click="openDeleteForIds([rec.record_id], rec.title)">
                      <Trash2 class="h-3.5 w-3.5" />
                      {{ rec.status === 'success' ? '查看删除范围' : '只删记录' }}
                    </button>
                  </div>
                </div>
              </div>
            </div>

            <!-- 第 2 行：紧凑单行 源 → 新（无多余大框；悬停看完整路径，手机端自动换行） -->
            <div class="mt-1.5 flex flex-col gap-1 sm:flex-row sm:items-center sm:gap-2 pl-6 sm:pl-[54px] text-[11.5px] font-mono">
              <div class="flex min-w-0 items-center gap-1.5 sm:max-w-[44%]">
                <span class="shrink-0 rounded bg-[hsl(var(--muted))] px-1.5 py-0.2 font-sans text-[10px] font-medium text-[hsl(var(--muted-foreground))]">
                  源
                </span>
                <span
                  class="truncate text-[hsl(var(--muted-foreground))]"
                  :title="rec.origin_path || rec.origin_name"
                >
                  {{ rec.origin_path || rec.origin_name || '-' }}
                </span>
              </div>
              <span class="hidden shrink-0 font-sans text-[hsl(var(--muted-foreground)/0.65)] sm:inline">→</span>
              <div class="flex min-w-0 flex-1 items-center gap-1.5">
                <span
                  class="shrink-0 rounded px-1.5 py-0.2 font-sans text-[10px] font-medium"
                  :class="
                    rec.status === 'success'
                      ? 'bg-emerald-500/12 text-emerald-700 dark:text-emerald-400'
                      : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'
                  "
                >
                  {{ rec.status === 'success' ? '整理后' : '计划位置' }}
                </span>
                <span
                  class="truncate font-medium text-[hsl(var(--foreground)/0.92)]"
                  :title="rec.target_path || '-'"
                >
                  {{ rec.target_path || '-' }}
                </span>
              </div>
            </div>

            <!-- 异常提示：仅待确认 / 失败自动展开柔和一行原因；正常成功项完全静默降噪（悬停状态徽章查看） -->
            <div
              v-if="rec.reason && (rec.status === 'needs_confirm' || rec.status === 'failed')"
              class="mt-2 flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[11px] sm:ml-[54px]"
              :class="
                rec.status === 'needs_confirm'
                  ? 'border-rose-500/25 bg-rose-500/8 text-rose-700 dark:text-rose-300'
                  : 'border-amber-500/30 bg-amber-500/10 text-amber-800 dark:text-amber-300'
              "
            >
              <AlertCircle class="h-3.5 w-3.5 shrink-0" />
              <span class="truncate" :title="rec.reason">{{ rec.reason }}</span>
            </div>
          </article>
        </div>
      </div>

      <!-- Pagination -->
      <div
        v-if="total > 0"
        class="flex flex-wrap items-center justify-between gap-2 rounded-2xl border border-[hsl(var(--border)/0.65)] bg-[hsl(var(--card)/0.75)] px-4 py-2.5 text-xs text-[hsl(var(--muted-foreground))]"
      >
        <div class="flex items-center gap-2.5">
          <span>共 {{ total }} {{ filters.group_by === 'work' ? '部作品' : '条记录' }}</span>
          <select
            v-model.number="filters.page_size"
            class="h-7.5 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2 text-xs"
            @change="setFilterAndReload('page_size', filters.page_size)"
          >
            <option :value="20">20 / 页</option>
            <option :value="30">30 / 页</option>
            <option :value="50">50 / 页</option>
            <option :value="100">100 / 页</option>
          </select>
        </div>
        <div class="flex items-center gap-2">
          <Button variant="outline" size="sm" class="h-7.5 rounded-lg px-2" :disabled="loading || filters.page <= 1" @click="filters.page--; loadRecords()">
            <ChevronLeft class="h-3.5 w-3.5" />
          </Button>
          <span class="min-w-[54px] text-center font-medium text-[hsl(var(--foreground))]">{{ filters.page }} / {{ totalPages }}</span>
          <Button variant="outline" size="sm" class="h-7.5 rounded-lg px-2" :disabled="loading || filters.page >= totalPages" @click="filters.page++; loadRecords()">
            <ChevronRight class="h-3.5 w-3.5" />
          </Button>
        </div>
      </div>
      </div>
      </PageFrame>
    </div>

    <!-- 底部悬浮批量操作栏 -->
    <div
      v-if="canWrite && selectedIds.length > 0"
      class="fixed bottom-[calc(84px+env(safe-area-inset-bottom,0px))] left-1/2 z-40 flex max-w-[calc(100vw-1.5rem)] -translate-x-1/2 flex-wrap items-center justify-center gap-2.5 rounded-2xl border border-[hsl(var(--primary)/0.45)] bg-[hsl(var(--card)/0.95)] px-4 py-2 shadow-xl backdrop-blur-md md:bottom-6 md:rounded-full"
    >
      <span class="text-xs font-semibold text-[hsl(var(--foreground))]">已选 {{ selectedIds.length }} 项</span>
      <Button
        size="sm"
        variant="outline"
        class="h-7 rounded-full text-xs"
        :disabled="hasMixedBatchSelection"
        :title="hasMixedBatchSelection ? '跨账号或云盘与本地混选不支持批量重整' : '批量重新整理已选记录'"
        @click="openBatchManualOrganize(selectedRecords)"
      >
        <Wand2 class="mr-1 h-3.5 w-3.5" />
        {{ hasMixedBatchSelection ? '跨源不可批量重整' : '批量重整' }}
      </Button>
      <Button
        v-if="selectedAbnormalIds.length > 0"
        size="sm"
        variant="outline"
        class="h-7 rounded-full text-xs"
        :disabled="batchIgnoring"
        title="仅消除选中失败或待确认记录的红点提示，不改动任何文件"
        @click="handleIgnoreRecords(selectedAbnormalIds)"
      >
        <Loader2 v-if="batchIgnoring" class="mr-1 h-3.5 w-3.5 animate-spin" />
        <EyeOff v-else class="mr-1 h-3.5 w-3.5" />
        标记已忽略 ({{ selectedAbnormalIds.length }})
      </Button>
      <Button
        size="sm"
        variant="destructive"
        class="h-7 rounded-full text-xs"
        @click="openDeleteForIds(selectedIds, `${selectedIds.length} 条记录`)"
      >
        <Trash2 class="mr-1 h-3.5 w-3.5" />
        查看批量删除范围
      </Button>
      <button
        type="button"
        class="rounded-full p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] cursor-pointer"
        title="清空选择 (Esc)"
        @click="replaceSelection()"
      >
        <X class="h-3.5 w-3.5" />
      </button>
    </div>

    <ManualOrganizeDrawer v-model:open="organizeDrawerOpen" :context="organizeContext" @applied="loadRecords()" />
    <ThoroughDeleteDialog v-model:open="deleteDialogOpen" :target="deleteTarget" @deleted="loadRecords()" />
    <OrganizeRunDrawer
      :open="confirmRunDrawer.open"
      :task-id="confirmRunDrawer.taskId"
      :task-name="confirmRunDrawer.taskName"
      :selected-run-id="confirmRunDrawer.selectedRunId"
      @close="closeConfirmDrawer"
      @changed="loadRecords()"
    />
  </div>
</template>
