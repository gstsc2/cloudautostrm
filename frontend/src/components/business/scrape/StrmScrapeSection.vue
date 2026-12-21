<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  Clock,
  FileSearch,
  FolderOpen,
  Image as ImageIcon,
  Loader2,
  Lock,
  Pause,
  Pencil,
  Play,
  RefreshCw,
  Search,
  Sparkles,
  Trash2,
  Unlock,
  X,
} from 'lucide-vue-next'

import { searchTMDB } from '@/api/media'
import {
  batchLockScrapeItems,
  cleanScrapeOrphans,
  fetchScrapeDirs,
  fetchScrapeItems,
  fetchScrapeOrphans,
  fetchScrapeProgress,
  refreshScrapeIndex,
  rematchScrapeItem,
  runScrape,
  scrapeSingleItem,
  stopScrape,
  toggleScrapeItemLock,
} from '@/api/strmScrape'
import MonitorModal from '@/components/business/monitor/MonitorModal.vue'
import StrmScrapeAiPreviewModal from '@/components/business/scrape/StrmScrapeAiPreviewModal.vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { Tooltip } from '@/components/ui/tooltip'
import { useToast } from '@/composables/useToast'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { TASK_RUN, TASK_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatTime, mediaTypeText } from '@/lib/monitorOrganize'
import { useAuthStore } from '@/stores/auth'
import type { TMDBBrief } from '@/types/media'
import type {
  ScrapeMode,
  StrmScrapeAiApplyResult,
  StrmScrapeDirItem,
  StrmScrapeItem,
  StrmScrapeOrphan,
  StrmScrapeProgress,
  StrmScrapeSummary,
} from '@/types/strmScrape'

const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const canRun = computed(() => auth.permissions.includes(TASK_RUN))
const { toast } = useToast()
const { confirm: confirmDialog } = useConfirmDialog()

const items = ref<StrmScrapeItem[]>([])
const totalCount = ref(0)
const currentPage = ref(1)
const PAGE_SIZE = 100
const selectedIds = ref<number[]>([])
const dirs = ref<StrmScrapeDirItem[]>([])
const orphans = ref<StrmScrapeOrphan[]>([])
const summary = ref<StrmScrapeSummary>({ total: 0, scraped: 0, pending: 0, failed: 0, doubt: 0, missing_nfo: 0, locked: 0, ai_fallback: 0 })
const loading = ref(true)
const hasLoadedOnce = ref(false)
const indexing = ref(false)
const submittingScrape = ref(false)
const batchLocking = ref(false)
const aiPreviewOpen = ref(false)
const pausing = ref(false)
const progress = ref<StrmScrapeProgress | null>(null)
const showFinishBanner = ref(false)
const tipsOpen = ref(false)
const orphanModalOpen = ref(false)
const cleaningOrphans = ref(false)

type SpeedPresetKey = 'safe' | 'balanced' | 'fast'
const SPEED_PRESETS: Record<SpeedPresetKey, { label: string; concurrency: number; tmdb_qps: number }> = {
  safe: { label: '稳健防风控（2并发 · 3/s）', concurrency: 2, tmdb_qps: 3.0 },
  balanced: { label: '均衡推荐（3并发 · 5/s）', concurrency: 3, tmdb_qps: 5.0 },
  fast: { label: '高速首刮（5并发 · 8/s）', concurrency: 5, tmdb_qps: 8.0 },
}
const speedPreset = ref<SpeedPresetKey>('balanced')

const isRunning = computed(() => Boolean(progress.value?.running))
const isPaused = computed(() => Boolean(!progress.value?.running && progress.value?.paused))
const progressPercent = computed(() => {
  const p = progress.value
  if (!p) return 0
  if (typeof p.percent === 'number' && Number.isFinite(p.percent)) {
    return Math.max(0, Math.min(100, Math.round(p.percent)))
  }
  if (p.total > 0) return Math.max(0, Math.min(100, Math.round((p.processed / p.total) * 100)))
  return p.running ? 2 : 0
})

function formatDuration(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return ''
  const s = Math.max(1, Math.round(seconds))
  if (s < 60) return `${s} 秒`
  const m = Math.floor(s / 60)
  const r = s % 60
  if (m < 60) return r >= 5 ? `${m} 分 ${r} 秒` : `${m} 分钟`
  const h = Math.floor(m / 60)
  const rm = m % 60
  return rm > 0 ? `${h} 小时 ${rm} 分` : `${h} 小时`
}

const liveEtaText = computed(() => {
  const p = progress.value
  if (!p || !p.running) return ''
  if (p.stage === 'indexing') return '正在建立索引...'
  if (p.stage === 'cooling_down') return '限流冷却退避中...'
  if (p.eta_seconds != null && p.eta_seconds > 0) return `预计剩余约 ${formatDuration(p.eta_seconds)}`
  return '预计剩余：估算中...'
})

let pollTimer: number | null = null
let pollAbort: AbortController | null = null
let pollDisposed = false
let pollInFlight = false
let pollTicks = 0
let hadObservedRunning = false

function stopProgressPoll() {
  if (pollTimer !== null) {
    window.clearTimeout(pollTimer)
    pollTimer = null
  }
  if (pollAbort !== null) {
    pollAbort.abort()
    pollAbort = null
  }
  pollInFlight = false
}

function scheduleProgressPoll(delayMs = 1200) {
  stopProgressPoll()
  if (pollDisposed) return
  pollTimer = window.setTimeout(() => {
    void pollProgressOnce()
  }, delayMs)
}

async function pollProgressOnce() {
  if (pollDisposed || pollInFlight) return
  pollInFlight = true
  const ctrl = new AbortController()
  pollAbort = ctrl
  try {
    const latest = await fetchScrapeProgress(ctrl.signal)
    if (pollDisposed) return
    progress.value = latest
    if (latest.running) {
      hadObservedRunning = true
      showFinishBanner.value = true
      pollTicks += 1
      if (pollTicks % 4 === 0) {
        void loadAll({ silent: true })
      }
      scheduleProgressPoll(1200)
      return
    }
    pausing.value = false
    if (hadObservedRunning) {
      hadObservedRunning = false
      showFinishBanner.value = true
      if (latest.paused) {
        toast.info('已安全暂停 NFO 补全', {
          description: latest.message || '已完成进度已完整保留，下次点击「从断点继续补全」即可续刮。',
        })
      } else if ((latest.failed || 0) > 0) {
        toast.info('NFO 补全已结束（含部分存疑/失败项）', {
          description: latest.message,
        })
      } else {
        toast.success('NFO 补全完成', {
          description: latest.message,
        })
      }
      await loadAll({ silent: true })
    }
  } catch {
    if (!pollDisposed && hadObservedRunning) {
      scheduleProgressPoll(2500)
    }
  } finally {
    pollInFlight = false
    if (pollAbort === ctrl) pollAbort = null
  }
}

async function syncProgressOnMount() {
  try {
    const latest = await fetchScrapeProgress()
    if (pollDisposed) return
    progress.value = latest
    if (latest.running) {
      hadObservedRunning = true
      showFinishBanner.value = true
      scheduleProgressPoll(1000)
    } else if (latest.paused) {
      showFinishBanner.value = true
    }
  } catch {
    // 忽略初始化探测失败
  }
}

const filter = reactive({
  q: '',
  status: '',
  dir_prefix: '',
  identify_source: '',
  only_missing_nfo: false,
  locked_only: false,
  mode: 'missing_only' as ScrapeMode,
  download_images: true,
  download_episode_thumbs: false,
  notify_emby: true,
})

// 仅在点击「搜索」/ 回车 / 清空时提交，避免输入一半尚未查询就让主按钮文案/载荷漂移
const appliedQ = ref('')
const rowBusy = reactive<Record<number, boolean>>({})
let loadSeq = 0
let loadAbort: AbortController | null = null

function isAbortError(err: unknown): boolean {
  const e = err as { code?: string; name?: string } | null | undefined
  return Boolean(e && (e.code === 'ERR_CANCELED' || e.name === 'CanceledError' || e.name === 'AbortError'))
}

function commitSearch() {
  appliedQ.value = filter.q.trim()
  void loadAll({ resetPage: true })
}

function clearSearch() {
  filter.q = ''
  if (appliedQ.value) {
    appliedQ.value = ''
    void loadAll({ resetPage: true })
  }
}

const selectedIdSet = computed(() => new Set(selectedIds.value))
const allPageSelected = computed(
  () => items.value.length > 0 && items.value.every((it) => selectedIdSet.value.has(it.id)),
)
const totalPages = computed(() => Math.max(1, Math.ceil(totalCount.value / PAGE_SIZE)))

function toggleSelectAllPage() {
  if (allPageSelected.value) {
    const pageSet = new Set(items.value.map((it) => it.id))
    selectedIds.value = selectedIds.value.filter((id) => !pageSet.has(id))
  } else {
    const merged = new Set(selectedIds.value)
    for (const it of items.value) merged.add(it.id)
    selectedIds.value = Array.from(merged)
  }
}

function toggleSelectRow(id: number) {
  if (selectedIdSet.value.has(id)) {
    selectedIds.value = selectedIds.value.filter((x) => x !== id)
  } else {
    selectedIds.value = [...selectedIds.value, id]
  }
}

function clearSelection() {
  selectedIds.value = []
}

type KpiCardKey = 'all' | 'scraped' | 'pending' | 'doubt' | 'failed' | 'missing_nfo' | 'locked'

const activeKpiKey = computed<KpiCardKey | null>(() => {
  if (filter.locked_only) return 'locked'
  if (filter.only_missing_nfo && !filter.status) return 'missing_nfo'
  if (!filter.only_missing_nfo && !filter.status) return 'all'
  if (filter.status === 'scraped') return 'scraped'
  if (filter.status === 'pending') return 'pending'
  if (filter.status === 'doubt') return 'doubt'
  if (filter.status === 'failed') return 'failed'
  return null
})

function selectKpiFilter(key: KpiCardKey) {
  filter.status = ''
  filter.only_missing_nfo = false
  filter.locked_only = false
  filter.identify_source = ''
  if (key === 'missing_nfo') {
    filter.only_missing_nfo = true
  } else if (key === 'locked') {
    filter.locked_only = true
  } else if (key !== 'all') {
    filter.status = key
  }
  currentPage.value = 1
  clearSelection()
  void loadAll()
}

const statusSelectValue = computed({
  get(): string {
    if (filter.locked_only) return 'locked'
    if (filter.only_missing_nfo && !filter.status) return 'missing_nfo'
    return filter.status
  },
  set(val: string) {
    filter.locked_only = false
    filter.only_missing_nfo = false
    filter.status = ''
    if (val === 'missing_nfo') {
      filter.only_missing_nfo = true
    } else if (val === 'locked') {
      filter.locked_only = true
    } else {
      filter.status = val
    }
    currentPage.value = 1
    clearSelection()
    void loadAll()
  },
})

const isLockedOnlyWithoutSelection = computed(() => filter.locked_only && selectedIds.value.length === 0)

const topAiPreviewDisabledReason = computed(() => {
  if (selectedIds.value.length > 0) return ''
  if (filter.locked_only) return '已锁定条目不会自动经 AI 兜底覆盖，请在下方勾选条目或切换筛选'
  if (filter.identify_source) return '来源筛选视图下请在下方勾选需要预览的条目，或切回全部来源'
  return ''
})

const topAiPreviewDisabled = computed(
  () => (loading.value && !hasLoadedOnce.value) || isRunning.value || Boolean(topAiPreviewDisabledReason.value),
)

function openTopAiPreview() {
  if (topAiPreviewDisabled.value) return
  aiPreviewOpen.value = true
}

const hasTargetedFilter = computed(() =>
  Boolean(filter.status || filter.only_missing_nfo || filter.locked_only || filter.identify_source || appliedQ.value || filter.dir_prefix),
)

const aiPreviewStatuses = computed<string[] | undefined>(() => {
  if (!filter.status) return undefined
  const arr = filter.status.split(',').map((s) => s.trim()).filter(Boolean)
  return arr.length > 0 ? arr : undefined
})

const currentSpeedPreset = computed(() => SPEED_PRESETS[speedPreset.value] || SPEED_PRESETS.balanced)

function identifySourceLabel(src?: string | null): string {
  if (src === 'ai_hit') return 'AI 救回'
  if (src === 'ai_miss') return 'AI 未命中'
  if (src === 'manual') return '手动'
  if (src === 'tmdb') return 'TMDB'
  return '规则'
}

function identifySourceClass(src?: string | null): string {
  if (src === 'ai_hit') return 'border-violet-500/30 bg-violet-500/12 text-violet-700 dark:text-violet-300'
  if (src === 'ai_miss') return 'border-amber-500/30 bg-amber-500/12 text-amber-700 dark:text-amber-300'
  if (src === 'manual') return 'border-emerald-500/30 bg-emerald-500/12 text-emerald-700 dark:text-emerald-300'
  if (src === 'tmdb') return 'border-sky-500/25 bg-sky-500/10 text-sky-700 dark:text-sky-300'
  return 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.55)] text-[hsl(var(--muted-foreground))]'
}

function handleAiApplied(res: StrmScrapeAiApplyResult) {
  clearSelection()
  if (res.scrape?.progress) {
    progress.value = res.scrape.progress
    hadObservedRunning = true
    showFinishBanner.value = true
    scheduleProgressPoll(700)
    if (res.deferred_rescrape) {
      void loadAll({ pruneSelection: true })
    }
  } else {
    void loadAll({ pruneSelection: true })
  }
}

const runButtonLabel = computed(() => {
  if (filter.locked_only) {
    return '已锁定（请在下方勾选操作）'
  }
  if (filter.identify_source) {
    return '来源视图（请在下方勾选操作）'
  }
  if (isPaused.value && !hasTargetedFilter.value) {
    return '继续刮削'
  }
  if (filter.status === 'doubt') return `补刮存疑 (${totalCount.value})`
  if (filter.status === 'failed') return `补刮失败 (${totalCount.value})`
  if (filter.status === 'doubt,failed') return `补刮存疑+失败 (${totalCount.value})`
  if (filter.status === 'pending') return `补刮待刮削 (${totalCount.value})`
  if (filter.only_missing_nfo) return `补刮缺 NFO (${totalCount.value})`
  if (appliedQ.value) return `补刮搜索结果 (${totalCount.value})`
  if (filter.dir_prefix) return `补刮所选目录 (${totalCount.value})`
  return '开始刮削'
})

const rematchModal = reactive({
  open: false,
  saving: false,
  item: null as StrmScrapeItem | null,
  tmdbQuery: '',
  tmdbSearching: false,
  tmdbSearched: false,
  tmdbError: '',
  tmdbResults: [] as TMDBBrief[],
  form: {
    media_type: 'movie' as 'movie' | 'tv',
    tmdb_id: '' as string | number,
    title: '',
    year: '' as string | number,
    season: '' as string | number,
    episode: '' as string | number,
    lock: true,
    download_images: true,
    apply_to_dir: false,
  },
})

watch(
  () => rematchModal.form.media_type,
  (nextType) => {
    rematchModal.form.apply_to_dir = nextType === 'tv'
  },
)

async function loadAll(opts?: { silent?: boolean; resetPage?: boolean; pruneSelection?: boolean }) {
  if (opts?.resetPage) {
    currentPage.value = 1
    clearSelection()
  }
  const seq = ++loadSeq
  if (loadAbort) {
    loadAbort.abort()
    loadAbort = null
  }
  const ctrl = new AbortController()
  loadAbort = ctrl
  if (!opts?.silent) loading.value = true
  try {
    const [listRes, dirsRes] = await Promise.all([
      fetchScrapeItems(
        {
          q: appliedQ.value || undefined,
          status: filter.status || undefined,
          dir_prefix: filter.dir_prefix || undefined,
          only_missing_nfo: filter.only_missing_nfo || undefined,
          locked: filter.locked_only ? true : undefined,
          identify_source: filter.identify_source || undefined,
          page: currentPage.value,
          page_size: PAGE_SIZE,
        },
        ctrl.signal,
      ),
      fetchScrapeDirs(ctrl.signal),
    ])
    if (seq !== loadSeq || pollDisposed) return
    items.value = listRes.items
    totalCount.value = listRes.total
    summary.value = listRes.summary
    dirs.value = dirsRes
    hasLoadedOnce.value = true
    if (opts?.pruneSelection && selectedIds.value.length > 0) {
      const validIds = new Set(listRes.items.map((it) => it.id))
      selectedIds.value = selectedIds.value.filter((id) => validIds.has(id))
    }
  } catch (error) {
    if (seq !== loadSeq || pollDisposed || isAbortError(error)) return
    if (!opts?.silent) {
      toast.error(extractErrorMessage(error, '加载 STRM 刮削列表失败'))
    }
  } finally {
    if (loadAbort === ctrl) loadAbort = null
    if (seq === loadSeq && !opts?.silent) loading.value = false
  }
}

const tableContainer = ref<HTMLElement | null>(null)

async function goPage(nextPage: number) {
  const clamped = Math.max(1, Math.min(totalPages.value, nextPage))
  if (clamped === currentPage.value) return
  currentPage.value = clamped
  await loadAll()
  await nextTick()
  tableContainer.value?.scrollIntoView({ block: 'start', inline: 'nearest' })
}

async function handleRefreshIndex() {
  indexing.value = true
  try {
    const res = await refreshScrapeIndex()
    toast.success(res.message || '索引刷新完成')
    await loadAll({ pruneSelection: true })
  } catch (error) {
    toast.error(extractErrorMessage(error, '刷新索引失败'))
  } finally {
    indexing.value = false
  }
}

async function handleRunScrape(overrideMode?: ScrapeMode, explicitIds?: number[]) {
  if (submittingScrape.value || isRunning.value) return
  // 顶部主按钮传 undefined 表示针对当前筛选范围；勾选批量条显式传 selectedIds 专做已勾选操作（二者分工明确不重复）
  const idsToUse = explicitIds && explicitIds.length > 0 ? explicitIds : undefined
  if (!idsToUse && filter.locked_only) {
    toast.info('已锁定条目不会自动重刮，请在下方勾选需要补刮的条目或切换筛选')
    return
  }
  if (!idsToUse && filter.identify_source) {
    toast.info('来源筛选视图下请在下方勾选需要补刮的条目，或切回全部来源')
    return
  }
  submittingScrape.value = true
  pausing.value = false
  const preset = SPEED_PRESETS[speedPreset.value] || SPEED_PRESETS.balanced
  const effMode = overrideMode || filter.mode
  const statusesList = !idsToUse && filter.status
    ? filter.status.split(',').map((s) => s.trim()).filter(Boolean)
    : undefined
  try {
    const res = await runScrape({
      mode: idsToUse ? 'overwrite' : effMode,
      dir_prefix: idsToUse ? null : (filter.dir_prefix || null),
      item_ids: idsToUse,
      statuses: statusesList,
      only_missing_nfo: !idsToUse && filter.only_missing_nfo ? true : false,
      q: !idsToUse && appliedQ.value ? appliedQ.value : null,
      download_images: filter.download_images,
      download_episode_thumbs: filter.download_episode_thumbs,
      notify_emby: filter.notify_emby,
      async_mode: true,
      auto_refresh_index: !idsToUse && summary.value.total === 0,
      concurrency: preset.concurrency,
      tmdb_qps: preset.tmdb_qps,
    })
    if (!res.ok) {
      toast.error(res.message || '启动 NFO 补全失败')
      return
    }
    if (idsToUse) clearSelection()
    hadObservedRunning = true
    pollTicks = 0
    showFinishBanner.value = true
    if (res.progress) {
      progress.value = res.progress
    }
    toast.info(
      res.reused ? '已有 NFO 补全任务在后台运行，已自动接入实时进度' : '已启动后台 NFO 补全任务',
      {
        description: res.reused
          ? '可在下方查看实时进度，或随时点击「安全暂停」。'
          : '同剧多集已自动按作品合并加速，可在当前页查看实时进度并随时安全暂停。',
      },
    )
    scheduleProgressPoll(700)
  } catch (error) {
    toast.error(extractErrorMessage(error, '启动 NFO 补全失败'))
  } finally {
    submittingScrape.value = false
  }
}

async function handlePauseScrape() {
  if (pausing.value || !isRunning.value) return
  pausing.value = true
  try {
    const res = await stopScrape()
    if (res.progress) {
      progress.value = res.progress
    }
    toast.info('已发送安全暂停信号', {
      description: '当前作品写完即停，已完成进度与 NFO 文件完整保留，下次可直接续刮。',
    })
    scheduleProgressPoll(600)
  } catch (error) {
    pausing.value = false
    toast.error(extractErrorMessage(error, '暂停 NFO 补全失败'))
  }
}

async function handleScrapeOne(row: StrmScrapeItem) {
  if (rowBusy[row.id]) return
  rowBusy[row.id] = true
  try {
    await scrapeSingleItem(row.id, filter.download_images, filter.notify_emby)
    toast.success(`已重新刮削 ${row.file_name}`)
    await loadAll({ pruneSelection: true })
  } catch (error) {
    toast.error(extractErrorMessage(error, '刮削条目失败'))
  } finally {
    delete rowBusy[row.id]
  }
}

async function handleToggleLock(row: StrmScrapeItem) {
  if (rowBusy[row.id]) return
  rowBusy[row.id] = true
  try {
    await toggleScrapeItemLock(row.id, !row.locked)
    row.locked = !row.locked
    toast.success(row.locked ? '已锁定匹配' : '已解除锁定')
    void loadAll({ silent: true, pruneSelection: true })
  } catch (error) {
    toast.error(extractErrorMessage(error, '切换锁定失败'))
  } finally {
    delete rowBusy[row.id]
  }
}

async function handleBatchLock(locked: boolean) {
  if (batchLocking.value || isRunning.value || selectedIds.value.length === 0) return
  batchLocking.value = true
  try {
    const res = await batchLockScrapeItems([...selectedIds.value], locked)
    const count = Number(res.updated || 0)
    toast.success(locked ? `已批量锁定 ${count} 条匹配` : `已批量解锁 ${count} 条匹配`)
    clearSelection()
    await loadAll({ pruneSelection: true })
  } catch (error) {
    toast.error(extractErrorMessage(error, locked ? '批量锁定失败' : '批量解锁失败'))
  } finally {
    batchLocking.value = false
  }
}

function guessSearchQuery(row: StrmScrapeItem): string {
  if (row.title?.trim()) return row.title.trim()
  const base = (row.file_name || '').replace(/\.[^.]+$/, '')
  return base.replace(/[._]+/g, ' ').replace(/\b(19|20)\d{2}\b.*$/, '').trim() || base
}

function openRematch(row: StrmScrapeItem) {
  rematchModal.item = row
  rematchModal.tmdbQuery = guessSearchQuery(row)
  rematchModal.tmdbSearching = false
  rematchModal.tmdbSearched = false
  rematchModal.tmdbError = ''
  rematchModal.tmdbResults = []
  const initMediaType = row.media_type === 'tv' ? 'tv' : 'movie'
  rematchModal.form.media_type = initMediaType
  rematchModal.form.tmdb_id = row.tmdb_id ?? ''
  rematchModal.form.title = row.title || ''
  rematchModal.form.year = row.year ?? ''
  rematchModal.form.season = row.season ?? ''
  rematchModal.form.episode = row.episode ?? ''
  rematchModal.form.lock = true
  rematchModal.form.download_images = filter.download_images
  rematchModal.form.apply_to_dir = initMediaType === 'tv'
  rematchModal.open = true
}

function tmdbResultTitle(item: TMDBBrief): string {
  return String(item.title || item.name || item.original_title || item.original_name || '').trim()
}

function tmdbResultYear(item: TMDBBrief): string {
  const raw = String(item.release_date || item.first_air_date || '').trim()
  return raw.length >= 4 ? raw.slice(0, 4) : ''
}

function tmdbThumbUrl(path?: string | null): string {
  if (!path) return ''
  return `https://image.tmdb.org/t/p/w92${path}`
}

async function handleSearchRematchTmdb() {
  const q = rematchModal.tmdbQuery.trim()
  if (!q) {
    toast.error('请输入剧名或片名再搜索 TMDB')
    return
  }
  rematchModal.tmdbSearching = true
  rematchModal.tmdbError = ''
  try {
    const res = await searchTMDB({ q, type: 'multi', page: 1 })
    rematchModal.tmdbSearched = true
    if (!res.configured) {
      rematchModal.tmdbResults = []
      rematchModal.tmdbError = '尚未配置 TMDB API Key，请前往「系统设置 → TMDB 设置」填写'
      return
    }
    rematchModal.tmdbResults = (res.items || []).filter(
      (it) => (it.media_type === 'movie' || it.media_type === 'tv') && Number(it.id) > 0,
    ).slice(0, 12)
  } catch (error) {
    rematchModal.tmdbSearched = true
    rematchModal.tmdbResults = []
    rematchModal.tmdbError = extractErrorMessage(error, '搜索 TMDB 失败')
  } finally {
    rematchModal.tmdbSearching = false
  }
}

function applyRematchTmdbCandidate(item: TMDBBrief) {
  const mt = item.media_type === 'tv' ? 'tv' : 'movie'
  const title = tmdbResultTitle(item)
  const year = tmdbResultYear(item)
  rematchModal.form.media_type = mt
  rematchModal.form.tmdb_id = Number(item.id) || ''
  if (title) rematchModal.form.title = title
  if (year) rematchModal.form.year = Number(year)
  rematchModal.tmdbResults = []
  rematchModal.tmdbSearched = false
  toast.success(`已填入 ${title || `TMDB #${item.id}`}${year ? ` (${year})` : ''}`)
}

async function submitRematch() {
  if (!rematchModal.item) return
  const tid = Number(rematchModal.form.tmdb_id)
  if (!Number.isFinite(tid) || tid <= 0) {
    toast.error('请填写有效的 TMDB ID')
    return
  }
  rematchModal.saving = true
  try {
    const updated = await rematchScrapeItem(rematchModal.item.id, {
      media_type: rematchModal.form.media_type,
      tmdb_id: Math.trunc(tid),
      title: rematchModal.form.title.trim() || null,
      year: rematchModal.form.year !== '' ? Number(rematchModal.form.year) : null,
      season: rematchModal.form.season !== '' ? Number(rematchModal.form.season) : null,
      episode: rematchModal.form.episode !== '' ? Number(rematchModal.form.episode) : null,
      lock: rematchModal.form.lock,
      rescrape: true,
      download_images: rematchModal.form.download_images,
      apply_to_dir: rematchModal.form.media_type === 'tv' && rematchModal.form.apply_to_dir,
    })
    const cnt = updated.applied_count ?? 1
    if (updated.deferred_rescrape) {
      toast.info(
        `已更新同剧目录共 ${cnt} 集匹配信息，但当前已有刮削任务运行中，请待结束后再点击补刮剩余集数`,
      )
    } else {
      toast.success(
        cnt > 1
          ? `已应用到同剧目录共 ${cnt} 集并写入 NFO${cnt > 31 ? '（其余集数已入队后台补刮）' : ''}`
          : '已重新匹配并写入 NFO',
      )
    }
    rematchModal.open = false
    await loadAll({ pruneSelection: true })
    if (cnt > 31 && !updated.deferred_rescrape) {
      hadObservedRunning = true
      showFinishBanner.value = true
      scheduleProgressPoll(800)
    }
  } catch (error) {
    toast.error(extractErrorMessage(error, '重新匹配失败'))
  } finally {
    rematchModal.saving = false
  }
}

async function openOrphans() {
  orphanModalOpen.value = true
  try {
    orphans.value = await fetchScrapeOrphans()
  } catch (error) {
    toast.error(extractErrorMessage(error, '扫描孤立元数据失败'))
  }
}

function scrapeStatusText(status: string | undefined): string {
  const s = String(status || '').toLowerCase()
  if (s === 'scraped') return '已刮削'
  if (s === 'pending') return '待刮削'
  if (s === 'doubt') return '存疑'
  if (s === 'failed') return '失败'
  return s || '未知'
}

async function handleCleanOrphans() {
  const ok = await confirmDialog({
    title: '确认清理孤立元数据文件',
    description: `将删除本地 STRM 目录中不再对应任何 .strm 文件的孤立 .nfo 与海报/背景图（当前待清理 ${orphans.value.length} 项），操作不可撤销。`,
    confirmText: '确认清理',
    variant: 'destructive',
  })
  if (!ok) return
  cleaningOrphans.value = true
  try {
    const res = await cleanScrapeOrphans()
    toast.success(`已清理 ${res.deleted} 个孤立元数据文件`)
    orphans.value = await fetchScrapeOrphans()
  } catch (error) {
    toast.error(extractErrorMessage(error, '清理孤立元数据失败'))
  } finally {
    cleaningOrphans.value = false
  }
}

const route = useRoute()

onMounted(() => {
  const qDir = String(route.query.dir_prefix || '').trim()
  if (qDir) {
    filter.dir_prefix = qDir
  }
  const qSearch = String(route.query.q || '').trim()
  if (qSearch) {
    filter.q = qSearch
    appliedQ.value = qSearch
  }
  void loadAll()
  void syncProgressOnMount()
})

onBeforeUnmount(() => {
  pollDisposed = true
  stopProgressPoll()
  if (loadAbort) {
    loadAbort.abort()
    loadAbort = null
  }
})
</script>

<template>
  <div class="space-y-4">
    <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.2)] px-3.5 py-2.5 text-xs text-[hsl(var(--muted-foreground))] space-y-2">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="leading-relaxed">
          <span class="font-medium text-[hsl(var(--foreground))]">定位说明：</span>
          「NFO 刮削」专责给本地 <code>.strm</code> 批量补全 <code>.nfo</code> 元数据与海报/背景图（<strong>绝不移动或修改网盘原文件、不消耗网盘 API</strong>）；新文件自动入库归类请用<strong>「整理 → 监控与整理目录」</strong>，存量目录改名、搬移或手动刮削请用<strong>「整理 → 文件管理」</strong>。
        </div>
        <button
          type="button"
          class="inline-flex shrink-0 items-center gap-1 rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 py-1 text-[11px] font-medium text-[hsl(var(--foreground))] hover:bg-[hsl(var(--muted)/0.6)] transition cursor-pointer"
          @click="tipsOpen = !tipsOpen"
        >
          <Sparkles class="h-3 w-3 text-sky-500" />
          首次全量提速防风控建议
          <ChevronDown v-if="tipsOpen" class="h-3 w-3" />
          <ChevronRight v-else class="h-3 w-3" />
        </button>
      </div>
      <div
        v-if="tipsOpen"
        class="grid gap-1.5 border-t border-[hsl(var(--border)/0.6)] pt-2 text-[11.5px] leading-relaxed sm:grid-cols-2"
      >
        <div><strong class="text-[hsl(var(--foreground))]">① 作品聚合已内置：</strong>同剧 50/100 集自动合并为 1 部作品，只查 1 次 TMDB 与 1 次海报，请求量降 90%+，且自动复用已有 <code>.nfo</code> 的 TMDB ID。</div>
        <div><strong class="text-[hsl(var(--foreground))]">② 首刮关掉「分集缩略图」：</strong>每部剧只下 2 张海报/背景图很快；勾分集缩略图会暴增至数万张图，速度慢 10 倍（Emby 播放时可按需自拉）。</div>
        <div><strong class="text-[hsl(var(--foreground))]">③ 档位选择与 429 自动退避：</strong>整库首刮推荐「均衡推荐（3并发 · 5/s）」；若出站代理是独享节点可选「高速首刮（5并发 · 8/s）」，撞 TMDB 限流会自动降速冷却续跑。</div>
        <div><strong class="text-[hsl(var(--foreground))]">④ 随时安全暂停 / 分目录跑：</strong>点「安全暂停」1 秒内停下且保留所有已写 NFO，下次点「从断点继续补全」毫秒跳过已完成项；超大库也可按左上目录分批刮。</div>
      </div>
    </div>

    <!-- 实时后台补全进度卡 / 暂停续刮卡 / 完成汇总卡 -->
    <div
      v-if="progress && (isRunning || isPaused || (showFinishBanner && progress.finished_at))"
      class="rounded-xl border p-3.5 text-xs space-y-2.5"
      :class="
        isRunning
          ? progress.stage === 'cooling_down'
            ? 'border-amber-500/40 bg-amber-500/[0.07]'
            : 'border-sky-500/35 bg-sky-500/[0.06]'
          : isPaused
            ? 'border-amber-500/40 bg-amber-500/[0.07]'
            : (progress.failed || 0) > 0
              ? 'border-amber-500/35 bg-amber-500/[0.06]'
              : 'border-emerald-500/35 bg-emerald-500/[0.07]'
      "
    >
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex flex-wrap items-center gap-2">
          <span
            class="inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-[11px] font-semibold"
            :class="
              isRunning
                ? progress.stage === 'cooling_down'
                  ? 'bg-amber-500/20 text-amber-700 dark:text-amber-300'
                  : 'bg-sky-500/20 text-sky-700 dark:text-sky-300'
                : isPaused
                  ? 'bg-amber-500/20 text-amber-700 dark:text-amber-300'
                  : (progress.failed || 0) > 0
                    ? 'bg-amber-500/20 text-amber-700 dark:text-amber-300'
                    : 'bg-emerald-500/20 text-emerald-700 dark:text-emerald-300'
            "
          >
            <RefreshCw v-if="isRunning" class="h-3 w-3 animate-spin" />
            <AlertTriangle v-else-if="isPaused || (progress.failed || 0) > 0" class="h-3 w-3" />
            <CheckCircle2 v-else class="h-3 w-3" />
            {{
              isRunning
                ? progress.stage === 'indexing'
                  ? '正在扫描 .strm 索引'
                  : progress.stage === 'cooling_down'
                    ? 'TMDB 限流自适应冷却中'
                    : '后台 NFO 补全运行中'
                : isPaused
                  ? '已安全暂停（进度已保留）'
                  : '本次 NFO 补全已完成'
            }}
          </span>
          <span v-if="progress.elapsed_sec" class="text-[11px] text-[hsl(var(--muted-foreground))] tabular-nums">
            已耗时 {{ formatDuration(progress.elapsed_sec) }}
          </span>
          <span
            v-if="liveEtaText"
            class="inline-flex items-center gap-1 rounded-full bg-sky-500/12 px-2 py-0.5 text-[10.5px] font-medium text-sky-700 dark:text-sky-300 tabular-nums"
          >
            <Clock class="h-3 w-3" />
            {{ liveEtaText }}
          </span>
          <span
            v-if="isRunning && progress.rate_per_sec"
            class="text-[11px] text-[hsl(var(--muted-foreground))] tabular-nums"
          >
            {{ progress.rate_per_sec }} 条/秒 · {{ progress.workers || 1 }} 并发
          </span>
        </div>

        <div class="flex items-center gap-2">
          <span class="font-mono text-xs font-semibold tabular-nums text-[hsl(var(--foreground))]">
            <span v-if="progress.total > 0" class="mr-1.5 font-normal text-[hsl(var(--muted-foreground))]">
              {{ progress.processed }} / {{ progress.total }}
            </span>
            {{ progressPercent }}%
          </span>
          <Button
            v-if="isRunning && canRun"
            size="sm"
            variant="outline"
            class="h-7 px-2.5 text-xs border-amber-500/45 text-amber-700 hover:bg-amber-500/10 dark:text-amber-300"
            :disabled="pausing || Boolean(progress.pause_requested)"
            @click="handlePauseScrape"
          >
            <Pause class="mr-1 h-3 w-3" />
            {{ pausing || progress.pause_requested ? '暂停中...' : '安全暂停' }}
          </Button>
          <Button
            v-else-if="isPaused && canRun"
            size="sm"
            class="h-7 px-2.5 text-xs"
            :disabled="submittingScrape"
            @click="handleRunScrape('missing_only')"
          >
            <Play class="mr-1 h-3 w-3" />
            从断点继续补全
          </Button>
          <button
            v-if="!isRunning"
            type="button"
            class="inline-flex h-6 w-6 items-center justify-center rounded-md text-[hsl(var(--muted-foreground))] hover:bg-black/5 hover:text-[hsl(var(--foreground))] dark:hover:bg-white/10 cursor-pointer"
            title="收起进度提示"
            @click="showFinishBanner = false"
          >
            <X class="h-3.5 w-3.5" />
          </button>
        </div>
      </div>

      <!-- 进度条轨道 -->
      <div class="h-2 w-full overflow-hidden rounded-full bg-[hsl(var(--muted))]">
        <div
          class="h-full rounded-full transition-all duration-300"
          :class="
            isPaused || progress.stage === 'cooling_down'
              ? 'bg-amber-500'
              : isRunning
                ? 'bg-sky-500'
                : 'bg-emerald-500'
          "
          :style="{ width: `${Math.max(isRunning ? 3 : 0, progressPercent)}%` }"
        />
      </div>

      <!-- 4 项实时统计 -->
      <div class="grid grid-cols-2 gap-2 sm:grid-cols-4 text-[11px]">
        <div class="rounded-lg bg-[hsl(var(--background)/0.7)] px-2.5 py-1.5">
          <div class="text-[hsl(var(--muted-foreground))]">作品目录进度</div>
          <div class="font-semibold tabular-nums text-[hsl(var(--foreground))]">
            {{ progress.works_total ? `${progress.works_done ?? 0} / ${progress.works_total} 部` : '统计中' }}
          </div>
        </div>
        <div class="rounded-lg bg-[hsl(var(--background)/0.7)] px-2.5 py-1.5">
          <div class="text-[hsl(var(--muted-foreground))]">成功 / 跳过 / 失败</div>
          <div class="font-semibold tabular-nums text-[hsl(var(--foreground))]">
            <span class="text-emerald-600 dark:text-emerald-400">{{ progress.scraped }}</span>
            <span class="mx-1 text-[hsl(var(--muted-foreground))]">/</span>
            <span>{{ progress.skipped }}</span>
            <span class="mx-1 text-[hsl(var(--muted-foreground))]">/</span>
            <span :class="progress.failed > 0 ? 'text-rose-600 dark:text-rose-400' : ''">{{ progress.failed }}</span>
          </div>
        </div>
        <div class="rounded-lg bg-[hsl(var(--background)/0.7)] px-2.5 py-1.5">
          <div class="text-[hsl(var(--muted-foreground))]">TMDB 缓存命中 / 实时请求</div>
          <div class="font-semibold tabular-nums text-[hsl(var(--foreground))]">
            {{ progress.tmdb_cache_hits ?? 0 }} / {{ progress.tmdb_api_calls ?? 0 }}
            <span v-if="(progress.rate_limited_events ?? 0) > 0" class="ml-1 text-amber-600 dark:text-amber-300">
              (退避 {{ progress.rate_limited_events }})
            </span>
          </div>
        </div>
        <div class="rounded-lg bg-[hsl(var(--background)/0.7)] px-2.5 py-1.5 min-w-0">
          <div class="text-[hsl(var(--muted-foreground))]">当前处理</div>
          <div class="truncate font-mono text-[10.5px] text-[hsl(var(--foreground))]" :title="progress.current || progress.message">
            {{ progress.current || (isRunning ? '准备中...' : '—') }}
          </div>
        </div>
      </div>

      <div class="truncate text-[11px] text-[hsl(var(--muted-foreground))]" :title="progress.message">
        {{ progress.message }}
      </div>
    </div>
    <!-- 汇总卡片（点击即按对应范围筛选，底部「开始刮削」按钮自动同步「所见即所刮」） -->
    <div class="grid grid-cols-2 gap-2 sm:grid-cols-4 lg:grid-cols-7">
      <button
        type="button"
        class="rounded-lg border px-3 py-2 text-left transition cursor-pointer"
        :class="activeKpiKey === 'all' ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.07)] ring-1 ring-[hsl(var(--primary)/0.3)]' : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] hover:bg-[hsl(var(--muted)/0.3)]'"
        @click="selectKpiFilter('all')"
      >
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">全部 STRM</div>
        <div class="mt-0.5 text-base font-semibold tabular-nums">{{ hasLoadedOnce ? summary.total : '…' }}</div>
      </button>
      <button
        type="button"
        class="rounded-lg border px-3 py-2 text-left transition cursor-pointer"
        :class="activeKpiKey === 'scraped' ? 'border-emerald-500/70 bg-emerald-500/[0.08] ring-1 ring-emerald-500/30' : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] hover:bg-[hsl(var(--muted)/0.3)]'"
        @click="selectKpiFilter('scraped')"
      >
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">已刮削</div>
        <div class="mt-0.5 text-base font-semibold text-emerald-600 tabular-nums">{{ hasLoadedOnce ? summary.scraped : '…' }}</div>
      </button>
      <button
        type="button"
        class="rounded-lg border px-3 py-2 text-left transition cursor-pointer"
        :class="activeKpiKey === 'pending' ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.07)] ring-1 ring-[hsl(var(--primary)/0.3)]' : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] hover:bg-[hsl(var(--muted)/0.3)]'"
        @click="selectKpiFilter('pending')"
      >
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">待刮削</div>
        <div class="mt-0.5 text-base font-semibold tabular-nums">{{ hasLoadedOnce ? summary.pending : '…' }}</div>
      </button>
      <button
        type="button"
        class="rounded-lg border px-3 py-2 text-left transition cursor-pointer"
        :class="activeKpiKey === 'doubt' ? 'border-amber-500/70 bg-amber-500/[0.09] ring-1 ring-amber-500/30' : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] hover:bg-[hsl(var(--muted)/0.3)]'"
        title="点击只看存疑项并定向补刮"
        @click="selectKpiFilter('doubt')"
      >
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">存疑</div>
        <div class="mt-0.5 text-base font-semibold text-amber-600 tabular-nums">{{ hasLoadedOnce ? summary.doubt : '…' }}</div>
      </button>
      <button
        type="button"
        class="rounded-lg border px-3 py-2 text-left transition cursor-pointer"
        :class="activeKpiKey === 'failed' ? 'border-rose-500/70 bg-rose-500/[0.09] ring-1 ring-rose-500/30' : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] hover:bg-[hsl(var(--muted)/0.3)]'"
        title="点击只看失败项并定向补刮"
        @click="selectKpiFilter('failed')"
      >
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">失败</div>
        <div class="mt-0.5 text-base font-semibold text-rose-600 tabular-nums">{{ hasLoadedOnce ? summary.failed : '…' }}</div>
      </button>
      <button
        type="button"
        class="rounded-lg border px-3 py-2 text-left transition cursor-pointer"
        :class="activeKpiKey === 'missing_nfo' ? 'border-sky-500/70 bg-sky-500/[0.09] ring-1 ring-sky-500/30' : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] hover:bg-[hsl(var(--muted)/0.3)]'"
        title="点击只看缺 NFO 项并定向补刮"
        @click="selectKpiFilter('missing_nfo')"
      >
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">缺 NFO</div>
        <div class="mt-0.5 text-base font-semibold tabular-nums">{{ hasLoadedOnce ? summary.missing_nfo : '…' }}</div>
      </button>
      <button
        type="button"
        class="rounded-lg border px-3 py-2 text-left transition cursor-pointer"
        :class="activeKpiKey === 'locked' ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.07)] ring-1 ring-[hsl(var(--primary)/0.3)]' : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] hover:bg-[hsl(var(--muted)/0.3)]'"
        @click="selectKpiFilter('locked')"
      >
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">已锁定</div>
        <div class="mt-0.5 text-base font-semibold tabular-nums">{{ hasLoadedOnce ? summary.locked : '…' }}</div>
      </button>
    </div>

    <!-- 工具栏 -->
    <div class="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3">
      <div class="flex flex-wrap items-center gap-2">
        <div class="flex items-center gap-1.5">
          <div class="relative w-52 sm:w-56">
            <Search class="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[hsl(var(--muted-foreground))]" />
            <Input v-model="filter.q" class="pl-9 pr-7" placeholder="搜索标题 / 文件名" @keyup.enter="commitSearch" />
            <button
              v-if="filter.q || appliedQ"
              type="button"
              class="absolute right-2 top-1/2 -translate-y-1/2 text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
              aria-label="清空搜索"
              @click="clearSearch"
            >
              <X class="h-3.5 w-3.5" />
            </button>
          </div>
          <Button variant="outline" size="sm" class="h-10 shrink-0 px-2.5 text-xs" :disabled="loading" @click="commitSearch">
            搜索
          </Button>
        </div>
        <select v-model="filter.dir_prefix" class="h-10 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs" @change="loadAll({ resetPage: true })">
          <option value="">全部目录</option>
          <option v-if="filter.dir_prefix && !dirs.some((d) => d.dir === filter.dir_prefix)" :value="filter.dir_prefix">
            {{ filter.dir_prefix }}
          </option>
          <option v-for="d in dirs" :key="d.dir" :value="d.dir">{{ d.label }} ({{ d.total }})</option>
        </select>
        <select v-model="statusSelectValue" class="h-10 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs">
          <option value="">全部状态</option>
          <option value="doubt,failed">存疑 + 失败</option>
          <option value="doubt">仅存疑</option>
          <option value="failed">仅失败</option>
          <option value="missing_nfo">仅缺 NFO</option>
          <option value="pending">待刮削</option>
          <option value="scraped">已刮削</option>
          <option value="locked">已锁定</option>
        </select>
        <select
          v-model="filter.identify_source"
          class="h-10 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs"
          title="按识别来源筛选（支持仅看 AI 兜底记录）"
          @change="loadAll({ resetPage: true })"
        >
          <option value="">全部来源</option>
          <option value="ai">仅看 AI 兜底{{ (summary.ai_fallback || 0) > 0 ? ` (${summary.ai_fallback})` : '' }}</option>
          <option value="ai_hit">AI 救回</option>
          <option value="ai_miss">AI 未命中</option>
          <option value="tmdb">TMDB</option>
          <option value="rule">规则</option>
          <option value="manual">手动重匹配</option>
        </select>
        <select v-model="filter.mode" class="h-10 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs" :disabled="isRunning">
          <option value="missing_only">仅补缺失 NFO</option>
          <option value="overwrite">全量覆盖 NFO</option>
        </select>
        <select
          v-model="speedPreset"
          class="h-10 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs"
          title="控制并发作品数与 TMDB 令牌桶速率（遇 429 自动降速冷却）"
          :disabled="isRunning"
        >
          <option value="safe">{{ SPEED_PRESETS.safe.label }}</option>
          <option value="balanced">{{ SPEED_PRESETS.balanced.label }}</option>
          <option value="fast">{{ SPEED_PRESETS.fast.label }}</option>
        </select>
        <label class="flex items-center gap-1.5 text-xs">
          <input v-model="filter.download_images" type="checkbox" class="h-3.5 w-3.5" :disabled="isRunning" />
          下载海报/背景图
        </label>
        <label class="flex items-center gap-1.5 text-xs" title="首次全量刮削建议保持关闭，可省 90%+ 图片请求与磁盘空间">
          <input v-model="filter.download_episode_thumbs" type="checkbox" class="h-3.5 w-3.5" :disabled="isRunning" />
          分集缩略图
        </label>
        <label class="flex items-center gap-1.5 text-xs" title="补全成功后仅局部通知 Emby/Jellyfin/Plex 刷新本次写入 NFO 的作品目录，不触发全库重扫">
          <input v-model="filter.notify_emby" type="checkbox" class="h-3.5 w-3.5" :disabled="isRunning" />
          通知 Emby 刷新
        </label>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <Tooltip text="重扫本地 /strm 目录同步索引（更新版本不会清空已有索引，日常无需重复点击；仅在外部手动拷入新文件时使用）">
          <Button variant="outline" size="sm" :disabled="!canRun || (loading && !hasLoadedOnce) || indexing || isRunning" @click="handleRefreshIndex">
            <Loader2 v-if="indexing" class="mr-1 h-3.5 w-3.5 animate-spin" />
            <FolderOpen v-else class="mr-1 h-3.5 w-3.5" />
            刷新索引
          </Button>
        </Tooltip>
        <Button
          v-if="isRunning"
          size="sm"
          variant="outline"
          class="border-amber-500/45 text-amber-700 hover:bg-amber-500/10 dark:text-amber-300"
          :disabled="!canRun || pausing || Boolean(progress?.pause_requested)"
          @click="handlePauseScrape"
        >
          <Pause class="mr-1 h-3.5 w-3.5" />
          {{ pausing || progress?.pause_requested ? '暂停中...' : '安全暂停' }}
        </Button>
        <Button
          v-else
          size="sm"
          :disabled="!canRun || (loading && !hasLoadedOnce) || submittingScrape || filter.locked_only || Boolean(filter.identify_source) || (hasTargetedFilter && totalCount === 0)"
          :title="filter.locked_only ? '已锁定条目不会自动重刮，请在下方勾选需要补刮的条目或切换筛选' : (filter.identify_source ? '来源筛选视图下请在下方勾选需要补刮的条目，或切回全部来源' : undefined)"
          @click="handleRunScrape()"
        >
          <Loader2 v-if="submittingScrape" class="mr-1 h-3.5 w-3.5 animate-spin" />
          <Play v-else class="mr-1 h-3.5 w-3.5" />
          {{ runButtonLabel }}
        </Button>
        <Tooltip :text="topAiPreviewDisabledReason || '纯只读预览 AI 对当前存疑/失败或已勾选作品的识别效果，确认满意后再一键同意写入 NFO'">
          <Button
            v-if="canRun"
            variant="outline"
            size="sm"
            class="border-violet-500/35 text-violet-700 hover:bg-violet-500/10 dark:text-violet-300"
            :disabled="topAiPreviewDisabled"
            :title="topAiPreviewDisabledReason || undefined"
            @click="openTopAiPreview"
          >
            <Sparkles class="mr-1 h-3.5 w-3.5" />
            AI 兜底预览
          </Button>
        </Tooltip>
        <Button variant="outline" size="sm" :disabled="isRunning" @click="openOrphans">
          <Trash2 class="mr-1 h-3.5 w-3.5" />
          清理孤立元数据
        </Button>
      </div>
    </div>

    <!-- 已锁定视图定向提示 -->
    <div
      v-if="isLockedOnlyWithoutSelection"
      class="flex flex-wrap items-center gap-2 rounded-xl border border-amber-500/30 bg-amber-500/8 px-3.5 py-2 text-xs text-amber-700 dark:text-amber-300"
    >
      <Lock class="h-3.5 w-3.5 shrink-0" />
      <span>已锁定条目不会自动重刮，请勾选需要补刮的条目或切换筛选。</span>
    </div>

    <!-- 已勾选批量条 -->
    <div
      v-if="selectedIds.length > 0"
      class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[hsl(var(--primary)/0.35)] bg-[hsl(var(--primary)/0.07)] px-3.5 py-2 text-xs"
    >
      <span class="font-medium text-[hsl(var(--foreground))]">已勾选 {{ selectedIds.length }} 个 STRM 条目</span>
      <div class="flex flex-wrap items-center gap-2">
        <Button
          v-if="canRun"
          size="sm"
          class="h-7 px-2.5 text-xs"
          :disabled="isRunning || submittingScrape || batchLocking"
          @click="handleRunScrape('overwrite', selectedIds)"
        >
          <Play class="mr-1 h-3 w-3" />
          立即补刮已勾选 ({{ selectedIds.length }})
        </Button>
        <Tooltip v-if="canRun" text="用 AI 兜底预览已勾选作品的识别结果，同意后再写入 NFO">
          <Button
            size="sm"
            variant="outline"
            class="h-7 border-violet-500/35 px-2.5 text-xs text-violet-700 hover:bg-violet-500/10 dark:text-violet-300"
            :disabled="isRunning || batchLocking"
            @click="aiPreviewOpen = true"
          >
            <Sparkles class="mr-1 h-3 w-3" />
            AI 预览已勾选
          </Button>
        </Tooltip>
        <Tooltip v-if="canWrite" text="锁定后全量/补刮不会覆盖已勾选条目的 TMDB 匹配">
          <Button
            size="sm"
            variant="outline"
            class="h-7 px-2.5 text-xs"
            :disabled="isRunning || batchLocking"
            @click="handleBatchLock(true)"
          >
            <Loader2 v-if="batchLocking" class="mr-1 h-3 w-3 animate-spin" />
            <Lock v-else class="mr-1 h-3 w-3" />
            批量锁定
          </Button>
        </Tooltip>
        <Tooltip v-if="canWrite" text="解除已勾选条目的锁定，使其重新参与自动刮削">
          <Button
            size="sm"
            variant="outline"
            class="h-7 px-2.5 text-xs"
            :disabled="isRunning || batchLocking"
            @click="handleBatchLock(false)"
          >
            <Unlock class="mr-1 h-3 w-3" />
            批量解锁
          </Button>
        </Tooltip>
        <Button size="sm" variant="ghost" class="h-7 px-2 text-xs" :disabled="batchLocking" @click="clearSelection">
          清空勾选
        </Button>
      </div>
    </div>

    <!-- 列表 -->
    <div ref="tableContainer" class="scroll-mt-16 overflow-hidden rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))]">
      <div v-if="loading && !items.length" class="px-4 py-14 text-center text-sm text-[hsl(var(--muted-foreground))]">
        <Loader2 class="mx-auto mb-2.5 h-7 w-7 animate-spin text-[hsl(var(--primary))]" />
        正在加载 STRM 索引，请稍候…
      </div>
      <div v-else-if="!items.length" class="px-4 py-14 text-center text-sm text-[hsl(var(--muted-foreground))]">
        <FileSearch class="mx-auto mb-2 h-8 w-8 opacity-60" />
        暂无符合条件的 STRM 条目；若本地 STRM 目录已有文件，请先点「刷新索引」或切换顶部状态筛选。
      </div>
      <div v-else class="overflow-x-auto">
        <table class="mp-table-lg w-full text-xs">
          <thead class="bg-[hsl(var(--muted))]/60 text-left text-[hsl(var(--muted-foreground))]">
            <tr>
              <th v-if="canRun || canWrite" class="w-9 px-2.5 py-2.5">
                <input
                  type="checkbox"
                  class="h-3.5 w-3.5 cursor-pointer"
                  :checked="allPageSelected"
                  title="全选/取消本页"
                  @change="toggleSelectAllPage"
                />
              </th>
              <th class="px-3 py-2.5">路径 / 文件名</th>
              <th class="px-3 py-2.5">类型</th>
              <th class="px-3 py-2.5">识别结果</th>
              <th class="px-3 py-2.5">TMDB</th>
              <th class="px-3 py-2.5">产物</th>
              <th class="px-3 py-2.5">状态</th>
              <th class="px-3 py-2.5 text-right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in items" :key="row.id" class="border-t border-[hsl(var(--border))] hover:bg-[hsl(var(--muted))]/25">
              <td v-if="canRun || canWrite" class="px-2.5 py-2 align-top">
                <input
                  type="checkbox"
                  class="mt-0.5 h-3.5 w-3.5 cursor-pointer"
                  :checked="selectedIdSet.has(row.id)"
                  @change="toggleSelectRow(row.id)"
                />
              </td>
              <td class="max-w-[210px] truncate px-2.5 py-2 font-mono" :title="row.rel_path">{{ row.rel_path }}</td>
              <td class="whitespace-nowrap px-2 py-2">{{ mediaTypeText(row.media_type) }}</td>
              <td class="max-w-[160px] truncate px-2.5 py-2">
                {{ row.title || '—' }}
                <span v-if="row.year" class="text-[hsl(var(--muted-foreground))]">({{ row.year }})</span>
                <span v-if="row.season != null || row.episode != null" class="ml-1 font-mono text-[hsl(var(--muted-foreground))]">
                  S{{ String(row.season ?? 0).padStart(2, '0') }}E{{ String(row.episode ?? 0).padStart(2, '0') }}
                </span>
              </td>
              <td class="whitespace-nowrap px-2 py-2">{{ row.tmdb_id ?? '—' }}</td>
              <td class="whitespace-nowrap px-2 py-2">
                <div class="flex items-center gap-1">
                  <span class="pill" :class="row.has_nfo ? 'pill--success' : 'pill--muted'">NFO</span>
                  <span class="pill" :class="row.has_poster ? 'pill--success' : 'pill--muted'">
                    <ImageIcon class="h-2.5 w-2.5" />
                    海报
                  </span>
                </div>
              </td>
              <td class="whitespace-nowrap px-2 py-2">
                <div class="flex flex-wrap items-center gap-1">
                  <span
                    class="pill"
                    :class="row.status === 'scraped' ? 'pill--success' : row.status === 'failed' ? 'pill--danger' : row.status === 'doubt' ? 'pill--warning' : 'pill--muted'"
                    :title="row.error || ''"
                  >
                    {{ scrapeStatusText(row.status) }}
                  </span>
                  <span
                    class="inline-flex items-center gap-0.5 rounded-full border px-1.5 py-0.2 text-[10px] font-medium"
                    :class="identifySourceClass(row.identify_source)"
                    :title="`识别来源：${identifySourceLabel(row.identify_source)}`"
                  >
                    <Sparkles v-if="row.identify_source === 'ai_hit'" class="h-2.5 w-2.5" />
                    {{ identifySourceLabel(row.identify_source) }}
                  </span>
                </div>
                <div v-if="row.error && (row.status === 'doubt' || row.status === 'failed')" class="mt-0.5 max-w-[180px] truncate text-[10px] text-rose-500/90" :title="row.error">
                  {{ row.error }}
                </div>
                <div v-else-if="row.scraped_at" class="mt-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
                  {{ formatTime(row.scraped_at) }}
                </div>
              </td>
              <td class="whitespace-nowrap px-2.5 py-2 text-right">
                <div class="inline-flex items-center gap-1">
                  <Tooltip v-if="canWrite" :text="row.locked ? '已锁定（点此解除锁定）' : '未锁定（点此锁定当前匹配，全量刮削时不覆盖）'">
                    <Button variant="ghost" size="sm" :disabled="Boolean(rowBusy[row.id])" @click="handleToggleLock(row)">
                      <Loader2 v-if="rowBusy[row.id]" class="h-3.5 w-3.5 animate-spin" />
                      <Lock v-else-if="row.locked" class="h-3.5 w-3.5 text-[hsl(var(--primary))]" />
                      <Unlock v-else class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
                    </Button>
                  </Tooltip>
                  <Button v-if="canWrite" variant="ghost" size="sm" :disabled="Boolean(rowBusy[row.id])" @click="openRematch(row)">
                    <Pencil class="mr-1 h-3 w-3" />
                    重匹配
                  </Button>
                  <Button v-if="canRun" variant="ghost" size="sm" :disabled="Boolean(rowBusy[row.id]) || isRunning" @click="handleScrapeOne(row)">
                    <RefreshCw class="mr-1 h-3 w-3" :class="rowBusy[row.id] ? 'animate-spin' : ''" />
                    刮削
                  </Button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <!-- 分页栏 -->
      <div
        v-if="totalCount > 0"
        class="flex flex-wrap items-center justify-between gap-2 border-t border-[hsl(var(--border))] px-3.5 py-2.5 text-xs text-[hsl(var(--muted-foreground))]"
      >
        <span class="tabular-nums">共 {{ totalCount }} 条 · 每页 {{ PAGE_SIZE }} 条</span>
        <div class="flex items-center gap-1.5">
          <Button size="sm" variant="outline" class="h-7 px-2 text-xs" :disabled="currentPage <= 1 || loading" @click="goPage(currentPage - 1)">
            <ChevronLeft class="h-3.5 w-3.5" />
            上一页
          </Button>
          <span class="px-2 tabular-nums text-[hsl(var(--foreground))]">{{ currentPage }} / {{ totalPages }}</span>
          <Button size="sm" variant="outline" class="h-7 px-2 text-xs" :disabled="currentPage >= totalPages || loading" @click="goPage(currentPage + 1)">
            下一页
            <ChevronRight class="h-3.5 w-3.5" />
          </Button>
        </div>
      </div>
    </div>

    <!-- 手动重匹配弹窗 -->
    <MonitorModal :open="rematchModal.open" title="手动重匹配并刮削" :subtitle="rematchModal.item?.rel_path || ''" @close="rematchModal.open = false">
      <div class="space-y-3">
        <!-- 快捷搜索 TMDB（点选自动填入类型 / TMDB ID / 标题 / 年份） -->
        <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.28)] p-2.5 space-y-2">
          <div class="flex items-center justify-between gap-2">
            <span class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">快捷搜索 TMDB（点选自动回填 ID / 标题 / 年份）</span>
          </div>
          <div class="flex items-center gap-2">
            <Input
              v-model="rematchModal.tmdbQuery"
              placeholder="输入片名或剧名搜索 TMDB..."
              class="h-9 flex-1 text-xs"
              @keyup.enter="handleSearchRematchTmdb"
            />
            <Button
              size="sm"
              variant="outline"
              class="h-9 shrink-0 px-3"
              :disabled="rematchModal.tmdbSearching"
              @click="handleSearchRematchTmdb"
            >
              <Loader2 v-if="rematchModal.tmdbSearching" class="mr-1 h-3.5 w-3.5 animate-spin" />
              <Search v-else class="mr-1 h-3.5 w-3.5" />
              搜索
            </Button>
          </div>

          <div v-if="rematchModal.tmdbError" class="text-[11px] text-rose-500">
            {{ rematchModal.tmdbError }}
          </div>
          <div
            v-else-if="rematchModal.tmdbResults.length"
            class="max-h-48 overflow-y-auto divide-y divide-[hsl(var(--border)/0.6)] rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))]"
          >
            <button
              v-for="cand in rematchModal.tmdbResults"
              :key="`${cand.media_type}-${cand.id}`"
              type="button"
              class="flex w-full items-center gap-2.5 px-2.5 py-2 text-left transition-colors hover:bg-[hsl(var(--accent))] cursor-pointer"
              @click="applyRematchTmdbCandidate(cand)"
            >
              <img
                v-if="tmdbThumbUrl(cand.poster_path)"
                :src="tmdbThumbUrl(cand.poster_path)"
                :alt="tmdbResultTitle(cand)"
                class="h-11 w-8 shrink-0 rounded object-cover bg-[hsl(var(--muted))]"
                loading="lazy"
              />
              <div v-else class="flex h-11 w-8 shrink-0 items-center justify-center rounded bg-[hsl(var(--muted))] text-[10px] text-[hsl(var(--muted-foreground))]">
                无图
              </div>
              <div class="min-w-0 flex-1">
                <div class="flex items-center gap-1.5">
                  <span
                    class="shrink-0 rounded px-1.5 py-0.2 text-[10px] font-semibold"
                    :class="cand.media_type === 'tv' ? 'bg-sky-500/15 text-sky-600 dark:text-sky-400' : 'bg-amber-500/15 text-amber-600 dark:text-amber-400'"
                  >
                    {{ cand.media_type === 'tv' ? '剧集' : '电影' }}
                  </span>
                  <span class="truncate text-xs font-medium text-[hsl(var(--foreground))]">{{ tmdbResultTitle(cand) }}</span>
                  <span v-if="tmdbResultYear(cand)" class="shrink-0 text-[11px] text-[hsl(var(--muted-foreground))]">
                    ({{ tmdbResultYear(cand) }})
                  </span>
                </div>
                <div class="mt-0.5 flex items-center gap-2 text-[11px] text-[hsl(var(--muted-foreground))]">
                  <span class="font-mono">TMDB #{{ cand.id }}</span>
                  <span v-if="cand.vote_average">★ {{ Number(cand.vote_average).toFixed(1) }}</span>
                  <span v-if="cand.original_title || cand.original_name" class="truncate opacity-80">
                    {{ cand.original_title || cand.original_name }}
                  </span>
                </div>
              </div>
            </button>
          </div>
          <div
            v-else-if="rematchModal.tmdbSearched && !rematchModal.tmdbSearching"
            class="text-[11px] text-[hsl(var(--muted-foreground))]"
          >
            未找到匹配结果，可尝试精简关键词或直接手动填写 TMDB ID。
          </div>
        </div>

        <div class="grid gap-3 sm:grid-cols-2">
          <label class="block">
            <span class="field-label">媒体类型</span>
            <select v-model="rematchModal.form.media_type" class="field-input">
              <option value="movie">电影</option>
              <option value="tv">剧集</option>
            </select>
          </label>
          <label class="block">
            <span class="field-label">TMDB ID（必填）</span>
            <Input v-model="rematchModal.form.tmdb_id" type="number" placeholder="如 10191" />
          </label>
        </div>
        <div class="grid gap-3 sm:grid-cols-3">
          <label class="block sm:col-span-2">
            <span class="field-label">标题（留空取 TMDB）</span>
            <Input v-model="rematchModal.form.title" />
          </label>
          <label class="block">
            <span class="field-label">年份</span>
            <Input v-model="rematchModal.form.year" type="number" />
          </label>
        </div>
        <div v-if="rematchModal.form.media_type === 'tv'" class="grid gap-3 sm:grid-cols-2">
          <label class="block">
            <span class="field-label">季</span>
            <Input v-model="rematchModal.form.season" type="number" min="0" />
          </label>
          <label class="block">
            <span class="field-label">集</span>
            <Input v-model="rematchModal.form.episode" type="number" min="0" />
          </label>
        </div>
        <div class="flex flex-wrap items-center gap-x-6 gap-y-2.5">
          <div class="flex items-center gap-2 text-xs">
            <ToggleSwitch v-model="rematchModal.form.lock" />
            <span>锁定（全量刮削时不覆盖此匹配）</span>
          </div>
          <div class="flex items-center gap-2 text-xs">
            <ToggleSwitch v-model="rematchModal.form.download_images" />
            <span>同时下载海报/背景图</span>
          </div>
          <div v-if="rematchModal.form.media_type === 'tv'" class="flex items-center gap-2 text-xs">
            <ToggleSwitch v-model="rematchModal.form.apply_to_dir" />
            <span>应用到同剧目录全部集数（保留各自季/集号）</span>
          </div>
        </div>
      </div>
      <template #footer>
        <Button variant="outline" size="sm" @click="rematchModal.open = false">取消</Button>
        <Button size="sm" :disabled="rematchModal.saving || !canWrite" @click="submitRematch">
          {{ rematchModal.saving ? '处理中…' : '保存并写入 NFO' }}
        </Button>
      </template>
    </MonitorModal>

    <!-- 孤立元数据清理弹窗 -->
    <MonitorModal :open="orphanModalOpen" title="孤立元数据清理" subtitle="没有对应 .strm 的残留 .nfo / poster.jpg / fanart.jpg / -thumb.jpg" @close="orphanModalOpen = false">
      <div v-if="!orphans.length" class="py-8 text-center text-xs text-[hsl(var(--muted-foreground))]">
        未发现孤立元数据文件
      </div>
      <div v-else class="max-h-80 overflow-auto rounded-lg border border-[hsl(var(--border))]">
        <table class="mp-table w-full text-xs">
          <thead class="bg-[hsl(var(--muted))]/60 text-left">
            <tr>
              <th class="px-3 py-2">相对路径</th>
              <th class="px-3 py-2">原因</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="o in orphans" :key="o.rel_path" class="border-t border-[hsl(var(--border))]">
              <td class="px-3 py-1.5 font-mono">{{ o.rel_path }}</td>
              <td class="px-3 py-1.5 text-[hsl(var(--muted-foreground))]">{{ o.reason }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <template #footer>
        <Button variant="outline" size="sm" @click="orphanModalOpen = false">关闭</Button>
        <Button size="sm" variant="destructive" :disabled="!orphans.length || cleaningOrphans || !canWrite" @click="handleCleanOrphans">
          {{ cleaningOrphans ? '清理中…' : `一键清理 (${orphans.length})` }}
        </Button>
      </template>
    </MonitorModal>

    <!-- AI 兜底预览与确认补全弹窗 -->
    <StrmScrapeAiPreviewModal
      :open="aiPreviewOpen"
      :can-write="canWrite"
      :item-ids="selectedIds.length > 0 ? selectedIds : undefined"
      :dir-prefix="filter.dir_prefix || undefined"
      :statuses="aiPreviewStatuses"
      :only-missing-nfo="filter.only_missing_nfo"
      :q="appliedQ || undefined"
      :download-images="filter.download_images"
      :download-episode-thumbs="filter.download_episode_thumbs"
      :notify-emby="filter.notify_emby"
      :concurrency="currentSpeedPreset.concurrency"
      :tmdb-qps="currentSpeedPreset.tmdb_qps"
      @close="aiPreviewOpen = false"
      @applied="handleAiApplied"
    />
  </div>
</template>
