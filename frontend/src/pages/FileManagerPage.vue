<script setup lang="ts">
import { driveSourceLabel } from '@/utils/driveType'
import BaseModal from '@/components/ui/BaseModal.vue'
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  Archive,
  ArrowDown,
  ArrowUp,
  ArrowUpDown,
  ChevronRight,
  Clock,
  Cloud,
  Eraser,
  File as FileIcon,
  Folder,
  FolderOpen,
  FolderPlus,
  HardDrive,
  History,
  Loader2,
  Lock,
  Pencil,
  Radio,
  RefreshCw,
  RotateCcw,
  Search,
  Sparkles,
  Trash2,
  Wand2,
  X,
} from 'lucide-vue-next'
import PageHeader from '@/components/ui/page-header/PageHeader.vue'
import PageFrame from '@/components/ui/page-frame/PageFrame.vue'
import { Button } from '@/components/ui/button'
import LongJobProgressBar from '@/components/common/LongJobProgressBar.vue'
import ManualOrganizeDrawer, { type ManualOrganizeContext } from '@/components/business/organize/ManualOrganizeDrawer.vue'
import ManualScrapeDialog, { type ManualScrapeContext } from '@/components/business/organize/ManualScrapeDialog.vue'
import ThoroughDeleteDialog, { type ThoroughDeleteTarget } from '@/components/business/organize/ThoroughDeleteDialog.vue'
import RedundantSection from '@/components/business/monitor/RedundantSection.vue'
import { fetchRedundantStats } from '@/api/opsCenter'
import {
  browseStorageDir,
  cancelManualOrganizeJob,
  evictGhostCache,
  fetchManualOrganizeJob,
  fetchManualOrganizeState,
  fetchOrganizeBatches,
  fetchStorageSources,
  mkdirInStorage,
  renameInStorage,
  rollbackOrganizeBatch,
  searchStorageFiles,
} from '@/api/organizeHub'
import { useToast } from '@/composables/useToast'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { TASK_WRITE } from '@/constants/permissions'
import { formatBytes } from '@/lib/capacity'
import { parseServerDate } from '@/lib/datetime'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatTime } from '@/lib/monitorOrganize'
import { useAuthStore } from '@/stores/auth'
import type {
  ManualOrganizeJobSnapshot,
  OrganizeBatchItem,
  StorageActiveWriteLease,
  StorageBrowseProfileSummary,
  StorageEntryItem,
  StorageSourceItem,
} from '@/types/organizeHub'

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const { toast } = useToast()
const { confirm: confirmDialog, prompt: promptDialog } = useConfirmDialog()

// 整理冗余区收敛为工具栏按钮 + 侧滑抽屉，全宽单面板浏览，并兼容旧 ?tab=redundant 路由
const redundantDrawerOpen = ref(route.query.tab === 'redundant')
const redundantCount = ref(0)
const redundantRoot = ref('/冗余')
const redundantRoots = ref<string[]>(['/冗余'])

async function loadRedundantSummary() {
  try {
    const st = await fetchRedundantStats()
    redundantCount.value = Number(st?.files || 0)
    if (st?.root) redundantRoot.value = String(st.root).trim() || '/冗余'
    const rawRoots = Array.isArray((st as { roots?: unknown })?.roots) ? ((st as { roots?: unknown[] }).roots || []) : []
    const parsedRoots = rawRoots.map((r) => String(r || '').trim().replace(/\/+$/, '')).filter(Boolean)
    redundantRoots.value = parsedRoots.length ? parsedRoots : [redundantRoot.value.replace(/\/+$/, '') || '/冗余']
  } catch {
    // 无权限或暂不可用时静默忽略角标
  }
}

function openRedundantDrawer() {
  redundantDrawerOpen.value = true
  if (route.query.tab !== 'redundant') {
    void router.replace({ path: route.path, query: { ...route.query, tab: 'redundant' } })
  }
}

function closeRedundantDrawer() {
  redundantDrawerOpen.value = false
  if (route.query.tab === 'redundant') {
    const nextQuery = { ...route.query }
    delete nextQuery.tab
    void router.replace({ path: route.path, query: nextQuery })
  }
  void loadRedundantSummary()
}

const isInRedundantDir = computed(() => {
  const cur = String(currentPath.value || '').trim().replace(/\/+$/, '')
  if (!cur) return false
  return redundantRoots.value.some((root) => {
    const cleanRoot = String(root || '').trim().replace(/\/+$/, '')
    return Boolean(cleanRoot) && (cur === cleanRoot || cur.startsWith(`${cleanRoot}/`))
  })
})

watch(
  () => route.query.tab,
  (val) => {
    redundantDrawerOpen.value = String(val || '') === 'redundant'
  },
)

// ---------------- 统一文件浏览 & 零风控两层搜索 ----------------
const sources = ref<StorageSourceItem[]>([])
const activeSourceKey = ref('')
const currentPath = ref('')
const breadcrumbs = ref<Array<{ name: string; path: string }>>([])
const fromCache = ref(false)
const cachedAt = ref<string | null>(null)
const entries = ref<StorageEntryItem[]>([])
const loading = ref(false)
const refreshing = ref(false)

// 第 1 层：当前目录瞬时过滤（0 网络请求）
const instantFilter = ref('')
const caseSensitive = ref(false)
const searchInputRef = ref<HTMLInputElement | null>(null)

// 第十区 A-3 / B-5 / B-6：写锁防撞 + 缓存新鲜度/分区 + 软 TTL 静默刷新 + 一键实时浏览开关
const activeWrites = ref<StorageActiveWriteLease[]>([])
const cacheZone = ref<'hot' | 'cold' | 'normal' | 'local'>('normal')
const cacheAgeSeconds = ref<number | null>(null)
const cacheStale = ref(false)
const browseProfile = ref<StorageBrowseProfileSummary | null>(null)
const browseTruncated = ref(false)
const browseCooldownSec = ref(0)
const liveBrowseMode = ref(false)
const silentRefreshing = ref(false)
const lastSilentRefreshAt = new Map<string, number>()
let writeWatchTimer: ReturnType<typeof setTimeout> | null = null
let bgRereadTimer: ReturnType<typeof setTimeout> | null = null
let writeWatchInFlight = false
let pageDisposed = false
let loadDirSeq = 0
let loadDirAbort: AbortController | null = null
let pendingDir: { source: string; path: string } | null = null

const isDirWriteLocked = computed(() => activeWrites.value.length > 0)

function stopWriteWatch() {
  if (writeWatchTimer !== null) {
    clearTimeout(writeWatchTimer)
    writeWatchTimer = null
  }
  if (bgRereadTimer !== null) {
    clearTimeout(bgRereadTimer)
    bgRereadTimer = null
  }
}

function syncWriteWatch() {
  stopWriteWatch()
  if (pageDisposed) return
  if (activeWrites.value.length > 0 && activeSourceKey.value) {
    writeWatchTimer = setTimeout(async () => {
      writeWatchTimer = null
      if (pageDisposed || writeWatchInFlight) return
      writeWatchInFlight = true
      try {
        await loadDir(false, currentPath.value, { silent: true })
      } finally {
        writeWatchInFlight = false
      }
    }, 4000)
  }
}

const cacheAgeTick = ref(0)
const cacheAgeUpdatedAt = ref(Date.now())
const cacheInfoPopoverOpen = ref(false)
let cacheAgeTimer: ReturnType<typeof setInterval> | null = null
let deepSearchSeq = 0
let deepSearchAbort: AbortController | null = null

const liveCacheAgeSeconds = computed<number | null>(() => {
  void cacheAgeTick.value
  if (cacheAgeSeconds.value === null || cacheAgeSeconds.value === undefined) return null
  const delta = Math.max(0, Math.floor((Date.now() - cacheAgeUpdatedAt.value) / 1000))
  return cacheAgeSeconds.value + delta
})

function formatCacheAgeLabel(ageSec: number | null): string {
  if (ageSec === null || ageSec === undefined) return ''
  if (ageSec < 60) return `${ageSec} 秒前`
  const mins = Math.floor(ageSec / 60)
  if (mins < 60) return `${mins} 分钟前`
  const hrs = Math.floor(mins / 60)
  if (hrs < 24) return `${hrs} 小时前`
  return `${Math.floor(hrs / 24)} 天前`
}

const cacheZoneLabel = computed(() => {
  if (cacheZone.value === 'hot') return '高频变动区'
  if (cacheZone.value === 'cold') return '媒体库冷区'
  return ''
})

const browseRiskBadge = computed(() => {
  const p = browseProfile.value
  if (!p) return null
  if (p.risk_level === 'strict') {
    return { label: '防风控保护', cls: 'border-amber-500/35 bg-amber-500/10 text-amber-700 dark:text-amber-300' }
  }
  if (p.risk_level === 'relaxed') {
    return { label: '标准直览', cls: 'border-sky-500/35 bg-sky-500/10 text-sky-700 dark:text-sky-300' }
  }
  return { label: '均衡策略', cls: 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.4)] text-[hsl(var(--muted-foreground))]' }
})

const cacheBadgeTooltip = computed(() => {
  const parts: string[] = []
  parts.push(cachedAt.value ? `最近缓存时间：${formatTime(cachedAt.value)}` : '本地目录缓存（0 网络请求 / 0 风控）')
  const p = browseProfile.value
  if (p) {
    const modeLabel = p.dir_id_mode === 'path' ? '路径直寻' : `ID 索引直查(根=${p.root_fid})`
    parts.push(
      `${p.display_name}：${modeLabel} · 热区 ${Math.round(p.hot_ttl_sec / 60)}m / 冷区 ${Math.round(p.cold_ttl_sec / 60)}m · 刷新冷却 ${p.min_refresh_interval_sec}s · 单次上限 ${p.max_items} 项`,
    )
    if (p.browse_note) parts.push(p.browse_note)
  }
  if (browseCooldownSec.value > 0) {
    parts.push(`风控冷静保护中（剩余约 ${Math.ceil(browseCooldownSec.value)}s），已优先秒返本地缓存`)
  }
  return parts.join('\n')
})

function toggleLiveBrowseMode() {
  liveBrowseMode.value = !liveBrowseMode.value
  if (liveBrowseMode.value) {
    toast.info('已开启「实时浏览」：翻目录将实时拉取当前层（每次 1 请求）')
    if (activeSource.value?.storage_kind === 'cloud') {
      void loadDir(true, currentPath.value)
    }
  } else {
    toast.info('已切回「零风控缓存浏览」（默认推荐）')
  }
}

// 第 2 层：跨子目录搜索（本地直搜 / 云盘默认搜本地缓存，显式点按钮才走云端单次搜）
const deepSearchMode = ref(false)
const deepSearchLoading = ref(false)
const deepSearchMessage = ref('')
const deepSearchItems = ref<StorageEntryItem[]>([])

// 选中项
const selectedEntries = ref<StorageEntryItem[]>([])
const selectedSet = computed(() => new Set(selectedEntries.value.map((e) => e.path)))

// 抽屉与弹窗
const organizeDrawerOpen = ref(false)
const organizeContext = ref<ManualOrganizeContext | null>(null)
const scrapeDialogOpen = ref(false)
const scrapeContext = ref<ManualScrapeContext | null>(null)
const deleteDialogOpen = ref(false)
const deleteTarget = ref<ThoroughDeleteTarget | null>(null)

// ---------------- 云盘 + 本地统一异步整理进度条与安全停止 ----------------
const activeJob = ref<ManualOrganizeJobSnapshot | null>(null)
const jobElapsedSec = ref(0)
const jobErrorMessage = ref<string | null>(null)
let jobPollTimer: ReturnType<typeof setInterval> | null = null
let jobPollInFlight = false
let jobPollAbort: AbortController | null = null
let jobStartedAtMs = 0

const jobRunning = computed(() => Boolean(activeJob.value && !activeJob.value.finished))
const jobPercent = computed<number | null>(() => {
  const j = activeJob.value
  if (!j || !j.total || j.total <= 0) return null
  return Math.min(100, Math.round((j.done / j.total) * 100))
})

function stopJobPolling() {
  if (jobPollTimer !== null) {
    clearInterval(jobPollTimer)
    jobPollTimer = null
  }
  if (jobPollAbort) {
    jobPollAbort.abort()
    jobPollAbort = null
  }
  jobPollInFlight = false
}

function startJobPolling(job: ManualOrganizeJobSnapshot) {
  stopJobPolling()
  if (pageDisposed) return
  activeJob.value = job
  jobErrorMessage.value = job.error || null
  jobStartedAtMs = job.started_at ? Date.parse(job.started_at) || Date.now() : Date.now()
  jobElapsedSec.value = Math.max(0, Math.floor((Date.now() - jobStartedAtMs) / 1000))
  if (job.finished) return

  const pollStartedMono = Date.now()
  const MAX_POLL_DURATION_MS = 60 * 60 * 1000
  jobPollTimer = setInterval(async () => {
    if (pageDisposed || !activeJob.value) {
      stopJobPolling()
      return
    }
    if (Date.now() - pollStartedMono > MAX_POLL_DURATION_MS) {
      stopJobPolling()
      return
    }
    if (jobPollInFlight) return
    jobPollInFlight = true
    const controller = new AbortController()
    jobPollAbort = controller
    jobElapsedSec.value = Math.max(0, Math.floor((Date.now() - jobStartedAtMs) / 1000))
    try {
      const snap = await fetchManualOrganizeJob(activeJob.value.job_id, controller.signal)
      if (pageDisposed || controller.signal.aborted) return
      activeJob.value = snap
      if (snap.finished) {
        stopJobPolling()
        if (snap.status === 'completed') {
          toast.success(snap.message || '后台整理已完成')
          jobErrorMessage.value = null
        } else if (snap.status === 'cancelled') {
          toast.info(snap.message || '后台整理已安全停止')
          jobErrorMessage.value = null
        } else {
          jobErrorMessage.value = snap.error || snap.message || '后台整理出现失败项'
          toast.error(jobErrorMessage.value)
        }
        await loadDir(activeSource.value?.storage_kind === 'cloud')
        if (historyDrawerOpen.value) {
          void loadBatches()
        }
      }
    } catch {
      if (!pageDisposed && !controller.signal.aborted) {
        stopJobPolling()
      }
    } finally {
      if (jobPollAbort === controller) {
        jobPollAbort = null
      }
      jobPollInFlight = false
    }
  }, 1200)
}

async function restoreRunningJobState() {
  try {
    const state = await fetchManualOrganizeState()
    if (state.running && state.active_job) {
      startJobPolling(state.active_job)
    }
  } catch {
    // 忽略首次轮询探活失败
  }
}

function handleAsyncOrganizeStarted(job: ManualOrganizeJobSnapshot) {
  startJobPolling(job)
}

async function handleCancelActiveJob() {
  if (!activeJob.value) return
  try {
    const snap = await cancelManualOrganizeJob(activeJob.value.job_id)
    activeJob.value = snap
    toast.info('已发送安全停止信号，当前文件处理完成后将自动中止')
  } catch (err) {
    toast.error(extractErrorMessage(err, '发送停止信号失败'))
  }
}

// ---------------- 整理历史与一键回滚（云盘 + 本地 + 兼容旧批次） ----------------
const historyDrawerOpen = ref(false)
const batchesLoading = ref(false)
const batches = ref<OrganizeBatchItem[]>([])
const rollingBackId = ref<number | null>(null)
const expandedBatchIds = ref<Record<string, boolean>>({})

function toggleExpandBatch(key: string) {
  expandedBatchIds.value = { ...expandedBatchIds.value, [key]: !expandedBatchIds.value[key] }
}

async function loadBatches() {
  batchesLoading.value = true
  try {
    const res = await fetchOrganizeBatches(30)
    batches.value = res.items || []
  } catch (err) {
    toast.error(extractErrorMessage(err, '加载整理历史失败'))
  } finally {
    batchesLoading.value = false
  }
}

function openHistoryDrawer() {
  historyDrawerOpen.value = true
  void loadBatches()
}

function closeHistoryDrawer() {
  historyDrawerOpen.value = false
  if (String(route.query.history || '') === '1') {
    const nextQuery = { ...route.query }
    delete nextQuery.history
    void router.replace({ path: route.path, query: nextQuery })
  }
}

watch(
  () => route.query.history,
  (val) => {
    if (String(val || '') === '1' && !historyDrawerOpen.value) {
      openHistoryDrawer()
    }
  },
)

async function handleRollbackBatch(batch: OrganizeBatchItem) {
  const ok = await confirmDialog({
    title: `回滚整理批次 #${batch.batch_id}`,
    description: `来源：${batch.source_label} · 共 ${batch.move_count} 个文件。\n将尝试把文件恢复回原文件名与原目录，并同步刷新缓存/STRM。`,
    confirmText: '确认回滚',
    variant: 'destructive',
  })
  if (!ok) return
  rollingBackId.value = batch.batch_id
  try {
    const res = await rollbackOrganizeBatch(batch.batch_id)
    if (res.ok) {
      toast.success(res.message || `已回滚 ${res.restored} 个文件`)
    } else {
      toast.info(res.message || `回滚部分完成：还原 ${res.restored} / 失败 ${res.failed}`)
    }
    await loadBatches()
    await loadDir(activeSource.value?.storage_kind === 'cloud')
  } catch (err) {
    toast.error(extractErrorMessage(err, '执行回滚失败'))
  } finally {
    rollingBackId.value = null
  }
}

const activeSource = computed(() => sources.value.find((s) => s.source_key === activeSourceKey.value) || null)

function wildcardMatch(name: string, query: string): boolean {
  const q = query.trim()
  if (!q) return true
  const hay = caseSensitive.value ? name : name.toLowerCase()
  const pat = caseSensitive.value ? q : q.toLowerCase()
  if (!pat.includes('*') && !pat.includes('?')) return hay.includes(pat)
  const escaped = pat.replace(/[.+^${}()|[\]\\]/g, '\\$&').replace(/\*/g, '.*').replace(/\?/g, '.')
  try {
    return new RegExp(escaped).test(hay)
  } catch {
    return hay.includes(pat)
  }
}

type FileSortField = 'name' | 'updated_at'
type FileSortOrder = 'asc' | 'desc'

const FM_SORT_STORAGE_KEY = 'cloudautostrm_fm_sort_v1'

function loadSavedSort(): { by: FileSortField; order: FileSortOrder } {
  try {
    const raw = localStorage.getItem(FM_SORT_STORAGE_KEY)
    if (raw) {
      const parsed = JSON.parse(raw)
      const by: FileSortField = parsed?.by === 'updated_at' ? 'updated_at' : 'name'
      const order: FileSortOrder = parsed?.order === 'desc' ? 'desc' : 'asc'
      return { by, order }
    }
  } catch {
    // 忽略本地存储异常
  }
  return { by: 'name', order: 'asc' }
}

const initialSort = loadSavedSort()
const sortBy = ref<FileSortField>(initialSort.by)
const sortOrder = ref<FileSortOrder>(initialSort.order)

function toggleSort(field: FileSortField) {
  if (sortBy.value === field) {
    sortOrder.value = sortOrder.value === 'asc' ? 'desc' : 'asc'
  } else {
    sortBy.value = field
    sortOrder.value = field === 'updated_at' ? 'desc' : 'asc'
  }
  try {
    localStorage.setItem(FM_SORT_STORAGE_KEY, JSON.stringify({ by: sortBy.value, order: sortOrder.value }))
  } catch {
    // 忽略本地存储写入失败
  }
}

const displayEntries = computed(() => {
  const base = deepSearchMode.value ? deepSearchItems.value : entries.value
  const q = instantFilter.value.trim()
  const filtered = !q || deepSearchMode.value ? base : base.filter((it) => wildcardMatch(it.name, q))
  const by = sortBy.value
  const dirMul = sortOrder.value === 'asc' ? 1 : -1
  return [...filtered].sort((a, b) => {
    // 文件夹始终排在文件前面，再按选定方式（名称 / 更新时间）排序
    if (a.is_dir !== b.is_dir) return a.is_dir ? -1 : 1
    if (by === 'updated_at') {
      const ta = parseServerDate(a.updated_at)?.getTime()
      const tb = parseServerDate(b.updated_at)?.getTime()
      const hasA = typeof ta === 'number' && Number.isFinite(ta)
      const hasB = typeof tb === 'number' && Number.isFinite(tb)
      if (hasA !== hasB) return hasA ? -1 : 1
      if (hasA && hasB && ta !== tb) return (ta - tb) * dirMul
    }
    return a.name.localeCompare(b.name, 'zh-CN', { numeric: true, sensitivity: 'base' }) * (by === 'name' ? dirMul : 1)
  })
})

async function loadSources() {
  try {
    const items = await fetchStorageSources()
    sources.value = items.map(item => item.storage_kind === 'cloud'
      ? { ...item, label: driveSourceLabel(item.label || item.drive_type) }
      : item)
    if (!activeSourceKey.value && sources.value.length > 0) {
      const qAccId = Number(route.query.account_id)
      const qAccName = String(route.query.account || '').trim()
      const qPath = String(route.query.path || '').trim()
      const matched =
        Number.isFinite(qAccId) && qAccId > 0
          ? sources.value.find((s) => s.storage_kind === 'cloud' && s.account_id === qAccId)
          : qAccName
            ? sources.value.find((s) => s.storage_kind === 'cloud' && s.account_name === qAccName)
            : null
      const sourceKey = String(route.query.source_key || '').trim()
      const requested = sources.value.find(s => s.source_key === sourceKey)
      const initSrc = requested || matched || sources.value[0]
      activeSourceKey.value = initSrc.source_key
      if (sourceKey && !requested) toast.info('找不到指定的存储位置，已打开默认目录')
      currentPath.value = sourceKey && !requested ? initSrc.root_path : qPath || initSrc.root_path
      await loadDir(false, currentPath.value, { initial: true })
    }
  } catch (err) {
    toast.error(extractErrorMessage(err, '加载存储源列表失败'))
  }
}

async function loadDir(refresh = false, targetPath?: string, opts?: { silent?: boolean; initial?: boolean }) {
  if (!activeSourceKey.value || pageDisposed) return
  const silent = Boolean(opts?.silent)
  const pathArg = targetPath ?? currentPath.value
  if (!silent && !refresh && pendingDir?.source === activeSourceKey.value && pendingDir.path === pathArg) return
  const effectiveRefresh = refresh || (liveBrowseMode.value && activeSource.value?.storage_kind === 'cloud' && !silent)
  const reqSeq = ++loadDirSeq
  if (!silent) {
    if (loadDirAbort) {
      loadDirAbort.abort()
      loadDirAbort = null
    }
    if (effectiveRefresh) refreshing.value = true
    else loading.value = true
    deepSearchMode.value = false
    deepSearchMessage.value = ''
    selectedEntries.value = []
  } else {
    silentRefreshing.value = true
  }
  const ctrl = new AbortController()
  if (!silent) {
    loadDirAbort = ctrl
    pendingDir = { source: activeSourceKey.value, path: pathArg }
  }
  const prevHadWrites = activeWrites.value.length > 0
  try {
    const res = await browseStorageDir(
      {
        source_key: activeSourceKey.value,
        path: pathArg,
        refresh: effectiveRefresh,
      },
      ctrl.signal,
    )
    if (pageDisposed || reqSeq !== loadDirSeq) return
    currentPath.value = res.path
    breadcrumbs.value = res.breadcrumbs || []
    fromCache.value = Boolean(res.from_cache)
    cachedAt.value = res.cached_at || null
    cacheZone.value = res.cache_zone || 'normal'
    cacheAgeSeconds.value = typeof res.cache_age_seconds === 'number' ? res.cache_age_seconds : null
    cacheAgeUpdatedAt.value = Date.now()
    cacheStale.value = Boolean(res.cache_stale)
    browseProfile.value = res.browse_profile || null
    const limit = res.browse_profile?.max_items ?? 1000
    browseTruncated.value = res.truncated === true && limit > 0 && res.items?.length >= limit
    browseCooldownSec.value = Number(res.cooldown_remaining_sec || 0)
    activeWrites.value = Array.isArray(res.active_writes) ? res.active_writes : []
    entries.value = res.items || []
    syncWriteWatch()

    if (refresh && !silent) {
      toast.success(
        browseTruncated.value
          ? `已刷新当前目录（已按 ${res.browse_profile?.display_name || '网盘'} 上限展示前 ${entries.value.length} 项）`
          : '已刷新当前目录',
      )
    } else if (prevHadWrites && activeWrites.value.length === 0) {
      // 后台写锁刚释放：自动静默刷新一次最新云端单层列表
      if (activeSource.value?.storage_kind === 'cloud') {
        void loadDir(true, res.path, { silent: true })
      }
    } else if (
      !opts?.initial
      && !silent
      && !effectiveRefresh
      && res.storage_kind === 'cloud'
      && res.from_cache
      && res.freshness_action === 'bg_refresh_queued'
      && activeWrites.value.length === 0
    ) {
      // v2.49.0: 后端已启动 Single-Flight 后台静默刷新，前端不再重复发 refresh=true（防双倍请求），仅 1.8s 后轻读一次本地缓存更新界面
      const key = `${activeSourceKey.value}:${res.path}`
      const nowMs = Date.now()
      const minGapMs = Math.max(30_000, Number(res.browse_profile?.min_refresh_interval_sec || 20) * 1000)
      if (nowMs - (lastSilentRefreshAt.get(key) || 0) >= minGapMs) {
        lastSilentRefreshAt.set(key, nowMs)
        const targetPathForReread = res.path
        const targetSrcForReread = activeSourceKey.value
        if (bgRereadTimer !== null) clearTimeout(bgRereadTimer)
        bgRereadTimer = setTimeout(() => {
          bgRereadTimer = null
          if (!pageDisposed && activeSourceKey.value === targetSrcForReread && currentPath.value === targetPathForReread) {
            void loadDir(false, targetPathForReread, { silent: true })
          }
        }, 1800)
      }
    }
  } catch (err: any) {
    if (pageDisposed || err?.code === 'ERR_CANCELED' || err?.name === 'CanceledError' || err?.name === 'AbortError') {
      return
    }
    if (reqSeq !== loadDirSeq) return
    if (!silent) toast.error(extractErrorMessage(err, '读取目录失败'))
  } finally {
    if (loadDirAbort === ctrl) {
      loadDirAbort = null
      pendingDir = null
    }
    if (reqSeq === loadDirSeq) {
      if (!silent) {
        loading.value = false
        refreshing.value = false
      } else {
        silentRefreshing.value = false
      }
    }
  }
}

function handleSwitchSource(key: string) {
  stopWriteWatch()
  if (deepSearchAbort) {
    deepSearchAbort.abort()
    deepSearchAbort = null
  }
  ++deepSearchSeq
  activeSourceKey.value = key
  const src = sources.value.find((s) => s.source_key === key)
  const rootPath = src?.root_path || '/'
  currentPath.value = rootPath
  // 切换存储源时立即清空上一账号的目录列表、面包屑与缓存标签，防止加载失败时跨账号串显旧文件
  entries.value = []
  breadcrumbs.value = [{ name: src?.account_name || src?.label || '根目录', path: rootPath }]
  fromCache.value = false
  cachedAt.value = null
  cacheZone.value = src?.storage_kind === 'local' ? 'local' : 'normal'
  cacheAgeSeconds.value = null
  cacheStale.value = false
  browseProfile.value = null
  browseTruncated.value = false
  browseCooldownSec.value = 0
  activeWrites.value = []
  silentRefreshing.value = false
  instantFilter.value = ''
  liveBrowseMode.value = false
  deepSearchMode.value = false
  deepSearchItems.value = []
  deepSearchMessage.value = ''
  selectedEntries.value = []
  cacheInfoPopoverOpen.value = false
  void loadDir(false, currentPath.value)
}

async function runDeepSearch(cloudLive = false) {
  const q = instantFilter.value.trim()
  if (!activeSourceKey.value) return
  if (!q) {
    searchInputRef.value?.focus()
    toast.info(cloudLive ? '请先在左侧输入至少 2 个字符后再点「云端实时搜」' : '请先在左侧搜索框输入关键词')
    return
  }
  if (cloudLive && q.replace(/[*?]/g, '').length < 2) {
    searchInputRef.value?.focus()
    toast.info('云端实时搜至少需要输入 2 个有效字符（防触发网盘风控）')
    return
  }
  if (deepSearchAbort) {
    deepSearchAbort.abort()
    deepSearchAbort = null
  }
  const reqSeq = ++deepSearchSeq
  const ctrl = new AbortController()
  deepSearchAbort = ctrl
  deepSearchLoading.value = true
  selectedEntries.value = []
  try {
    const res = await searchStorageFiles(
      {
        source_key: activeSourceKey.value,
        path: currentPath.value,
        q,
        case_sensitive: caseSensitive.value,
        cloud_live: cloudLive,
      },
      ctrl.signal,
    )
    if (pageDisposed || reqSeq !== deepSearchSeq) return
    deepSearchMode.value = true
    deepSearchItems.value = res.items || []
    deepSearchMessage.value = res.message || `共命中 ${deepSearchItems.value.length} 项`
  } catch (err: any) {
    if (pageDisposed || reqSeq !== deepSearchSeq || err?.code === 'ERR_CANCELED' || err?.name === 'CanceledError' || err?.name === 'AbortError') return
    toast.error(extractErrorMessage(err, '搜索失败'))
  } finally {
    if (deepSearchAbort === ctrl) deepSearchAbort = null
    if (reqSeq === deepSearchSeq) deepSearchLoading.value = false
  }
}

function exitDeepSearch() {
  deepSearchMode.value = false
  deepSearchItems.value = []
  deepSearchMessage.value = ''
}

function toggleSelect(entry: StorageEntryItem) {
  if (selectedSet.value.has(entry.path)) selectedEntries.value = selectedEntries.value.filter((e) => e.path !== entry.path)
  else selectedEntries.value.push({ ...entry })
}

function toggleSelectAll() {
  const all = displayEntries.value
  selectedEntries.value = all.length && all.every((e) => selectedSet.value.has(e.path)) ? [] : all.map((e) => ({ ...e }))
}

function openOrganizeForEntries(list: StorageEntryItem[]) {
  if (!activeSource.value || !list.length) return
  organizeContext.value = {
    storage_kind: activeSource.value.storage_kind,
    storage_label: activeSource.value.label,
    source_key: activeSource.value.source_key,
    account_id: activeSource.value.account_id,
    account_name: activeSource.value.account_name,
    target_root: currentPath.value,
    items: list.map((e) => ({
      path: e.path,
      origin_path: e.path,
      name: e.name,
      origin_name: e.name,
      fid: e.fid,
      is_dir: e.is_dir,
      size: e.size,
    })),
  }
  organizeDrawerOpen.value = true
}

function openScrapeForEntries(list: StorageEntryItem[]) {
  if (!activeSource.value || !list.length) return
  const first = list[0]
  scrapeContext.value = {
    storage_kind: activeSource.value.storage_kind,
    storage_label: activeSource.value.label,
    account_id: activeSource.value.account_id,
    account_name: activeSource.value.account_name,
    paths: list.map((e) => e.path),
    is_dirs: list.map((e) => Boolean(e.is_dir)),
    suggested_title: first.is_dir ? first.name.replace(/\s*\(\d{4}\)\s*$/, '').trim() : undefined,
  }
  scrapeDialogOpen.value = true
}

function openDeleteForEntries(list: StorageEntryItem[]) {
  if (!activeSource.value || !list.length) return
  deleteTarget.value = {
    kind: 'files',
    source_key: activeSource.value.source_key,
    title: list.length === 1 ? list[0].name : `${list.length} 个项目`,
    files: list.map((e) => ({ path: e.path, name: e.name, fid: e.fid, is_dir: e.is_dir, size: e.size, updated_at: e.updated_at })),
  }
  deleteDialogOpen.value = true
}

async function handleMkdir() {
  if (!activeSourceKey.value) return
  const name = await promptDialog({
    title: '新建文件夹',
    description: `将在当前目录 ${currentPath.value || '/'} 下创建新文件夹`,
    placeholder: '请输入新文件夹名称',
    confirmText: '创建',
  })
  if (!name || !name.trim()) return
  try {
    await mkdirInStorage({ source_key: activeSourceKey.value, parent_path: currentPath.value, name: name.trim() })
    toast.success(`已创建文件夹「${name.trim()}」`)
    await loadDir(activeSource.value?.storage_kind === 'cloud')
  } catch (err) {
    toast.error(extractErrorMessage(err, '创建文件夹失败'))
  }
}

async function handleRename(entry: StorageEntryItem) {
  if (!activeSourceKey.value) return
  const nextName = await promptDialog({
    title: '重命名项目',
    description: `原名称：${entry.name}`,
    defaultValue: entry.name,
    placeholder: '请输入新名称',
    confirmText: '保存名称',
  })
  if (!nextName || !nextName.trim() || nextName.trim() === entry.name) return
  try {
    await renameInStorage({
      source_key: activeSourceKey.value,
      path: entry.path,
      fid: entry.fid,
      new_name: nextName.trim(),
    })
    toast.success(`已重命名为「${nextName.trim()}」`)
    await loadDir(activeSource.value?.storage_kind === 'cloud')
  } catch (err) {
    toast.error(extractErrorMessage(err, '重命名失败'))
  }
}

async function handleEvictGhost(entry: StorageEntryItem) {
  if (!activeSourceKey.value) return
  try {
    const res = await evictGhostCache({ source_key: activeSourceKey.value, path: entry.path })
    toast.success(`已从本地缓存清理 ${res.evicted} 条幽灵记录`)
    await loadDir(false)
  } catch (err) {
    toast.error(extractErrorMessage(err, '清理缓存失败'))
  }
}

onMounted(() => {
  void loadSources()
  void restoreRunningJobState()
  void loadRedundantSummary()
  if (String(route.query.history || '') === '1') {
    void openHistoryDrawer()
  }
  cacheAgeTimer = setInterval(() => {
    cacheAgeTick.value += 1
  }, 15000)
})

onUnmounted(() => {
  pageDisposed = true
  if (cacheAgeTimer !== null) {
    clearInterval(cacheAgeTimer)
    cacheAgeTimer = null
  }
  if (loadDirAbort) {
    loadDirAbort.abort()
    loadDirAbort = null
  }
  if (deepSearchAbort) {
    deepSearchAbort.abort()
    deepSearchAbort = null
  }
  stopJobPolling()
  stopWriteWatch()
})
</script>

<template>
  <div class="min-h-full">
    <PageHeader
      title="文件管理"
      subtitle="统一浏览多网盘与授权本地目录——支持可视化整理/刮削、综艺重编、大目录后台进度，误操作可在工具栏「整理历史 / 回滚」一键还原"
      :icon="FolderOpen"
    />

    <div class="mx-auto w-full max-w-[1440px] px-4 py-5 sm:px-6">
      <PageFrame>
        <div class="space-y-4">
          <!-- 云盘 + 本地大目录自动异步进度条与安全停止 -->
          <LongJobProgressBar
          :running="jobRunning"
          :label="activeJob?.name || '后台手动整理中'"
          :stage="activeJob?.stage"
          :done="activeJob?.done"
          :total="activeJob?.total"
          :percent="jobPercent"
          :message="activeJob?.message"
          :elapsed-sec="jobElapsedSec"
          :error-message="jobErrorMessage"
          :cancellable="Boolean(activeJob?.stoppable && !activeJob?.cancel_requested)"
          cancel-label="安全停止"
          @cancel="handleCancelActiveJob"
        />

        <!-- 存储源切换 + 缓存新鲜度 + 操作 -->
        <div class="glass-card p-3.5 space-y-3">
          <div class="flex flex-wrap items-center justify-between gap-2.5">
            <div class="flex flex-wrap items-center gap-2">
              <select
                v-model="activeSourceKey"
                class="h-9 min-w-[200px] rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-3 text-xs font-medium"
                @change="handleSwitchSource(activeSourceKey)"
              >
                <option v-for="s in sources" :key="s.source_key" :value="s.source_key">
                  {{ s.storage_kind === 'cloud' ? '☁️ ' : '💾 ' }}{{ s.label }}
                </option>
              </select>

              <div v-if="activeSource?.storage_kind === 'cloud'" class="relative inline-flex items-center gap-1.5">
                <button
                  type="button"
                  class="inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-[11px] cursor-pointer transition hover:opacity-90"
                  :class="
                    !fromCache
                      ? 'border-emerald-500/35 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300'
                      : cacheStale
                        ? 'border-amber-500/35 bg-amber-500/10 text-amber-700 dark:text-amber-300'
                        : 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.45)] text-[hsl(var(--muted-foreground))]'
                  "
                  @click="cacheInfoPopoverOpen = !cacheInfoPopoverOpen"
                >
                  <Loader2 v-if="silentRefreshing" class="h-3 w-3 animate-spin" />
                  <Clock v-else class="h-3 w-3" />
                  <span v-if="silentRefreshing">后台静默刷新中...</span>
                  <span v-else-if="browseCooldownSec > 0">冷却保护 · 缓存</span>
                  <span v-else-if="!fromCache">实时 · 刚刚</span>
                  <span v-else>
                    缓存{{ formatCacheAgeLabel(liveCacheAgeSeconds) ? ` · ${formatCacheAgeLabel(liveCacheAgeSeconds)}` : '（0 风控）' }}
                  </span>
                  <span
                    v-if="cacheZoneLabel"
                    class="rounded bg-[hsl(var(--background)/0.75)] px-1.5 py-0.2 text-[10px] opacity-85"
                  >
                    {{ cacheZoneLabel }}
                  </span>
                </button>

                <button
                  v-if="browseRiskBadge"
                  type="button"
                  class="inline-flex items-center rounded-full border px-2 py-0.5 text-[10px] font-medium cursor-pointer transition hover:opacity-90"
                  :class="browseRiskBadge.cls"
                  @click="cacheInfoPopoverOpen = !cacheInfoPopoverOpen"
                >
                  {{ browseRiskBadge.label }}
                </button>

                <div
                  v-if="cacheInfoPopoverOpen"
                  class="absolute left-0 top-full z-40 mt-1.5 w-80 max-w-[85vw] rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3 text-[11px] leading-relaxed text-[hsl(var(--foreground))] shadow-lg whitespace-pre-line"
                >
                  <div class="mb-1 flex items-center justify-between font-semibold">
                    <span>目录缓存与浏览保护说明</span>
                    <button
                      type="button"
                      class="rounded p-0.5 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] cursor-pointer"
                      @click="cacheInfoPopoverOpen = false"
                    >
                      <X class="h-3 w-3" />
                    </button>
                  </div>
                  <div class="text-[hsl(var(--muted-foreground))]">{{ cacheBadgeTooltip }}</div>
                </div>
              </div>

              <button
                v-if="activeSource?.storage_kind === 'cloud'"
                type="button"
                class="inline-flex h-7 items-center gap-1 rounded-full border px-2.5 text-[11px] font-medium transition cursor-pointer"
                :class="
                  liveBrowseMode
                    ? 'border-emerald-500/50 bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                    : 'border-[hsl(var(--border))] bg-[hsl(var(--background))] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
                "
                title="默认关闭（0 风控读缓存）；开启后每次切换目录将实时拉取最新 1 层列表"
                @click="toggleLiveBrowseMode"
              >
                <Radio class="h-3 w-3" :class="liveBrowseMode ? 'animate-pulse' : ''" />
                <span>{{ liveBrowseMode ? '实时浏览：开' : '实时浏览：关' }}</span>
              </button>
            </div>

            <div class="flex flex-wrap items-center gap-1.5">
              <Button variant="outline" size="sm" class="h-8 text-xs" @click="openRedundantDrawer">
                <Archive class="mr-1 h-3.5 w-3.5" />
                整理冗余区
                <span
                  v-if="redundantCount > 0"
                  class="ml-1 inline-flex h-4 min-w-[16px] items-center justify-center rounded-full bg-amber-500/20 px-1 text-[10px] font-semibold text-amber-700 dark:text-amber-300"
                >
                  {{ redundantCount }}
                </span>
              </Button>
              <Button variant="outline" size="sm" class="h-8 text-xs" @click="openHistoryDrawer">
                <History class="mr-1 h-3.5 w-3.5" />
                整理历史 / 回滚
              </Button>
              <Button v-if="canWrite" variant="outline" size="sm" class="h-8 text-xs" :disabled="isDirWriteLocked" @click="handleMkdir">
                <FolderPlus class="mr-1 h-3.5 w-3.5" />
                新建文件夹
              </Button>
              <Button variant="outline" size="sm" class="h-8 text-xs" :disabled="refreshing || loading" @click="loadDir(true)">
                <RefreshCw class="mr-1 h-3.5 w-3.5" :class="{ 'animate-spin': refreshing }" />
                {{ activeSource?.storage_kind === 'cloud' ? '刷新当前目录（1次请求）' : '刷新目录' }}
              </Button>
            </div>
          </div>

          <!-- 浏览整理冗余目录时的快捷台账提示条 -->
          <div
            v-if="isInRedundantDir"
            class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-sky-500/35 bg-sky-500/10 px-3 py-2 text-xs text-sky-800 dark:text-sky-200"
          >
            <div class="flex items-center gap-2 min-w-0">
              <Archive class="h-3.5 w-3.5 shrink-0" />
              <span>当前位于整理冗余隔离目录（{{ redundantRoot }}），可打开台账按保留天数批量清理或一键还原至原路径。</span>
            </div>
            <Button variant="outline" size="sm" class="h-7 text-[11px]" @click="openRedundantDrawer">
              打开整理冗余区台账
            </Button>
          </div>

          <!-- 第十区 A-3：前台防撞横幅（后台监控/追剧/整理正在写入当前重叠目录时温和提示，释放后自动刷新） -->
          <div
            v-if="isDirWriteLocked"
            class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-800 dark:text-amber-200"
          >
            <div class="flex items-center gap-2 min-w-0">
              <Lock class="h-3.5 w-3.5 shrink-0" />
              <span class="truncate">
                后台任务正在写入当前目录：<strong>{{ activeWrites[0]?.owner || '写入任务' }}</strong>
                （已持续 {{ Math.round(activeWrites[0]?.held_seconds || 0) }}s），为避免撞车已临时暂停写操作，完成后将自动刷新列表。
              </span>
            </div>
            <Button variant="outline" size="sm" class="h-7 text-[11px]" @click="loadDir(false, currentPath, { silent: true })">
              立即检查
            </Button>
          </div>

          <!-- 面包屑导航 -->
          <div class="flex flex-wrap items-center gap-1 rounded-xl bg-[hsl(var(--muted)/0.35)] px-3 py-1.5 text-xs">
            <template v-for="(crumb, idx) in breadcrumbs" :key="crumb.path">
              <ChevronRight v-if="idx > 0" class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
              <button
                type="button"
                class="rounded px-1.5 py-0.5 transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                :class="idx === breadcrumbs.length - 1 ? 'font-semibold text-[hsl(var(--foreground))]' : 'text-[hsl(var(--muted-foreground))]'"
                @click="loadDir(false, crumb.path)"
              >
                {{ crumb.name }}
              </button>
            </template>
          </div>

          <!-- 零风控两层搜索栏 -->
          <div class="flex flex-wrap items-center gap-2">
            <div class="relative min-w-[220px] flex-1">
              <Search class="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[hsl(var(--muted-foreground))]" />
              <input
                ref="searchInputRef"
                v-model="instantFilter"
                type="text"
                placeholder="当前目录秒滤（支持 * / ?，0 请求）；按回车可跨子目录检索..."
                class="h-9 w-full rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] pl-9 pr-14 text-xs focus:border-[hsl(var(--primary))] focus:outline-none"
                @keyup.enter="runDeepSearch(false)"
              />
              <div class="absolute right-2 top-1/2 flex -translate-y-1/2 items-center gap-1">
                <button
                  type="button"
                  class="rounded px-1.5 py-0.5 font-mono text-[10px] transition cursor-pointer"
                  :class="caseSensitive ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]' : 'text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))]'"
                  title="区分大小写"
                  @click="caseSensitive = !caseSensitive"
                >
                  Aa
                </button>
                <button
                  v-if="instantFilter"
                  type="button"
                  class="text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                  @click="instantFilter = ''; exitDeepSearch()"
                >
                  <X class="h-3.5 w-3.5" />
                </button>
              </div>
            </div>

            <Button
              variant="outline"
              size="sm"
              class="h-9 text-xs"
              :disabled="deepSearchLoading"
              :title="instantFilter.trim() ? '在本地目录缓存中跨子目录检索（0 网络请求）' : '请先在左侧搜索框输入关键词'"
              @click="runDeepSearch(false)"
            >
              <Loader2 v-if="deepSearchLoading" class="mr-1 h-3.5 w-3.5 animate-spin" />
              <Search v-else class="mr-1 h-3.5 w-3.5" />
              {{ activeSource?.storage_kind === 'cloud' ? '缓存全盘搜（0风控）' : '递归子目录搜' }}
            </Button>
            <Button
              v-if="activeSource?.storage_kind === 'cloud'"
              variant="outline"
              size="sm"
              class="h-9 text-xs"
              :disabled="deepSearchLoading"
              title="显式发起单次网盘原生搜索（需输入至少 2 个字符，含 5 秒冷却防风控）"
              @click="runDeepSearch(true)"
            >
              <Sparkles class="mr-1 h-3.5 w-3.5 text-[hsl(var(--primary))]" />
              云端实时搜
            </Button>

            <!-- 网盘与本地文件夹通用排序切换（按名称 / 按时间，支持升降序） -->
            <div
              class="inline-flex h-9 items-center rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] p-0.5 text-xs"
              role="group"
              aria-label="文件夹与文件排序方式"
            >
              <button
                type="button"
                class="inline-flex h-7 items-center gap-1 rounded-lg px-2.5 font-medium transition cursor-pointer"
                :class="
                  sortBy === 'name'
                    ? 'bg-[hsl(var(--primary)/0.14)] text-[hsl(var(--primary))]'
                    : 'text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))]'
                "
                :title="sortBy === 'name' ? (sortOrder === 'asc' ? '当前按名称升序（A→Z），点击切换降序' : '当前按名称降序（Z→A），点击切换升序') : '按名称排序'"
                @click="toggleSort('name')"
              >
                <span>按名称</span>
                <ArrowUp v-if="sortBy === 'name' && sortOrder === 'asc'" class="h-3 w-3" />
                <ArrowDown v-else-if="sortBy === 'name' && sortOrder === 'desc'" class="h-3 w-3" />
              </button>
              <button
                type="button"
                class="inline-flex h-7 items-center gap-1 rounded-lg px-2.5 font-medium transition cursor-pointer"
                :class="
                  sortBy === 'updated_at'
                    ? 'bg-[hsl(var(--primary)/0.14)] text-[hsl(var(--primary))]'
                    : 'text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))]'
                "
                :title="sortBy === 'updated_at' ? (sortOrder === 'desc' ? '当前按时间最新优先，点击切换最早优先' : '当前按时间最早优先，点击切换最新优先') : '按更新时间排序（最新优先）'"
                @click="toggleSort('updated_at')"
              >
                <span>按时间</span>
                <ArrowUp v-if="sortBy === 'updated_at' && sortOrder === 'asc'" class="h-3 w-3" />
                <ArrowDown v-else-if="sortBy === 'updated_at' && sortOrder === 'desc'" class="h-3 w-3" />
              </button>
            </div>
          </div>

          <div v-if="deepSearchMode" class="flex items-center justify-between rounded-lg border border-sky-500/30 bg-sky-500/10 px-3 py-1.5 text-xs text-sky-700 dark:text-sky-300">
            <span>{{ deepSearchMessage }}</span>
            <button type="button" class="font-medium underline cursor-pointer" @click="exitDeepSearch">返回当前目录</button>
          </div>

          <!-- U-5: 超过当前网盘单次交互上限时的常驻温和提示 -->
          <div
            v-if="browseTruncated && entries.length > 0 && !deepSearchMode"
            class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-500/30 bg-amber-500/8 px-3 py-1.5 text-[11px] text-amber-800 dark:text-amber-200"
          >
            <span>
              当前目录内容较多，只显示前 {{ entries.length }} 项。可用上方「缓存全盘搜」查找其他文件。
            </span>
          </div>
        </div>

        <!-- 文件列表（切目录加载且已有内容时保留旧态半透明过渡，避免整页闪白） -->
        <div v-if="loading && !displayEntries.length" class="flex items-center justify-center py-16 text-xs text-[hsl(var(--muted-foreground))]">
          <Loader2 class="mr-2 h-4 w-4 animate-spin" />
          加载目录中...
        </div>

        <div v-else-if="!sources.length" class="glass-card py-16 px-4 text-center space-y-2.5">
          <Cloud class="mx-auto h-9 w-9 text-[hsl(var(--muted-foreground)/0.5)]" />
          <div class="text-sm font-medium text-[hsl(var(--foreground))]">尚未配置任何网盘或本地存储源</div>
          <p class="mx-auto max-w-md text-xs text-[hsl(var(--muted-foreground))]">
            先添加 1 个启用状态的网盘账号（支持 115 / 夸克 / 天翼 / 123 等一键扫码）或本地监控目录，即可在此统一浏览、整理与刮削。
          </p>
          <div class="pt-1 flex flex-wrap items-center justify-center gap-2">
            <Button size="sm" @click="router.push('/drives')">前往添加网盘</Button>
            <Button size="sm" variant="outline" @click="router.push('/organize/directories')">配置监控目录</Button>
          </div>
        </div>

        <div v-else-if="!displayEntries.length" class="glass-card py-16 text-center space-y-2">
          <FolderOpen class="mx-auto h-8 w-8 text-[hsl(var(--muted-foreground)/0.5)]" />
          <template v-if="!deepSearchMode && instantFilter.trim()">
            <div class="text-sm font-medium" role="status">
              当前关键词筛选下没有匹配项<span v-if="entries.length">（共 {{ entries.length }} 项已被筛选隐藏）</span>
            </div>
            <Button type="button" size="sm" variant="outline" @click="instantFilter = ''">清空筛选</Button>
          </template>
          <div v-else-if="deepSearchMode" class="text-sm font-medium">没有找到匹配的文件或文件夹</div>
          <template v-else>
            <div class="text-sm font-medium">当前目录为空</div>
            <p class="text-xs text-[hsl(var(--muted-foreground))]">
              若您刚在外部客户端上传了文件，请点击右上角「刷新当前目录」。
            </p>
          </template>
        </div>

        <div v-else class="glass-card overflow-hidden p-0 shadow-sm">
          <!-- Mobile select-all bar + touch card list (< md) -->
          <div class="flex items-center justify-between border-b border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] px-3.5 py-2.5 text-xs md:hidden">
            <label class="inline-flex items-center gap-2 font-medium text-[hsl(var(--foreground))] cursor-pointer">
              <input
                type="checkbox"
                class="h-4 w-4 accent-[hsl(var(--primary))] cursor-pointer"
                :checked="displayEntries.length > 0 && displayEntries.every((e) => selectedSet.has(e.path))"
                @change="toggleSelectAll"
              />
              <span>全选本页（{{ displayEntries.length }}）</span>
            </label>
            <span v-if="selectedEntries.length > 0" class="text-[11px] font-medium text-[hsl(var(--primary))]">
              已选 {{ selectedEntries.length }} 项
            </span>
          </div>
          <div class="divide-y divide-[hsl(var(--border)/0.55)] md:hidden">
            <div
              v-for="entry in displayEntries"
              :key="`m-${entry.path}`"
              class="space-y-2.5 px-3.5 py-3 transition-colors"
              :class="selectedSet.has(entry.path) ? 'bg-[hsl(var(--primary)/0.07)]' : ''"
            >
              <div class="flex items-start gap-2.5">
                <input
                  type="checkbox"
                  class="mt-1 h-4 w-4 shrink-0 accent-[hsl(var(--primary))] cursor-pointer"
                  :checked="selectedSet.has(entry.path)"
                  @change="toggleSelect(entry)"
                />
                <button
                  type="button"
                  class="flex min-w-0 flex-1 items-start gap-2 text-left"
                  :class="entry.is_dir ? 'cursor-pointer' : 'cursor-default'"
                  @click="entry.is_dir && $event.detail < 2 && loadDir(false, entry.path)"
                >
                  <Folder v-if="entry.is_dir" class="mt-0.5 h-4 w-4 shrink-0 text-amber-500" />
                  <FileIcon v-else class="mt-0.5 h-4 w-4 shrink-0 text-[hsl(var(--muted-foreground))]" />
                  <div class="min-w-0 flex-1">
                    <div
                      class="break-all text-[13.5px] leading-snug"
                      :class="entry.is_dir ? 'font-semibold text-[hsl(var(--foreground))]' : 'text-[hsl(var(--foreground))]'"
                    >
                      {{ entry.name }}
                    </div>
                    <div v-if="deepSearchMode" class="mt-0.5 truncate text-[11px] text-[hsl(var(--muted-foreground))]">
                      {{ entry.path }}
                    </div>
                    <div class="mt-1 flex flex-wrap items-center gap-x-2.5 gap-y-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                      <span>{{ entry.is_dir ? (entry.children_count != null ? `${entry.children_count} 项` : '目录') : formatBytes(entry.size) }}</span>
                      <span v-if="entry.updated_at">{{ formatTime(entry.updated_at) }}</span>
                    </div>
                  </div>
                </button>
              </div>
              <div v-if="canWrite" class="flex flex-wrap items-center gap-1.5 pl-6">
                <button
                  type="button"
                  class="inline-flex min-h-[34px] items-center gap-1 rounded-xl border border-[hsl(var(--border))] px-2.5 py-1 text-xs font-medium hover:bg-[hsl(var(--accent))] active:scale-95 disabled:opacity-45"
                  :disabled="isDirWriteLocked"
                  @click="openOrganizeForEntries([entry])"
                >
                  <Wand2 class="h-3.5 w-3.5 text-[hsl(var(--primary))]" />
                  整理
                </button>
                <button
                  type="button"
                  class="inline-flex min-h-[34px] items-center gap-1 rounded-xl border border-[hsl(var(--border))] px-2.5 py-1 text-xs font-medium hover:bg-[hsl(var(--accent))] active:scale-95"
                  @click="openScrapeForEntries([entry])"
                >
                  <Sparkles class="h-3.5 w-3.5 text-amber-500" />
                  刮削
                </button>
                <button
                  type="button"
                  class="inline-flex min-h-[34px] items-center gap-1 rounded-xl border border-[hsl(var(--border))] px-2.5 py-1 text-xs text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] active:scale-95 disabled:opacity-45"
                  :disabled="isDirWriteLocked"
                  @click="handleRename(entry)"
                >
                  <Pencil class="h-3.5 w-3.5" />
                  改名
                </button>
                <button
                  v-if="entry.from_cache"
                  type="button"
                  class="inline-flex min-h-[34px] items-center gap-1 rounded-xl border border-[hsl(var(--border))] px-2 py-1 text-xs text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] active:scale-95"
                  title="清理幽灵缓存"
                  @click="handleEvictGhost(entry)"
                >
                  <Eraser class="h-3.5 w-3.5" />
                </button>
                <button
                  type="button"
                  class="ml-auto inline-flex min-h-[34px] items-center gap-1 rounded-xl border border-rose-500/25 px-2.5 py-1 text-xs text-rose-500 hover:bg-rose-500/10 active:scale-95 disabled:opacity-45"
                  :disabled="isDirWriteLocked"
                  @click="openDeleteForEntries([entry])"
                >
                  <Trash2 class="h-3.5 w-3.5" />
                  删除
                </button>
              </div>
            </div>
          </div>

          <!-- Desktop table (>= md) -->
          <div class="hidden overflow-x-auto md:block">
          <table class="w-full text-left text-xs">
            <thead class="border-b border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.4)] text-[11px] text-[hsl(var(--muted-foreground))]">
              <tr>
                <th class="w-9 px-3 py-2.5">
                  <input
                    type="checkbox"
                    class="h-3.5 w-3.5 accent-[hsl(var(--primary))] cursor-pointer"
                    :checked="displayEntries.length > 0 && displayEntries.every((e) => selectedSet.has(e.path))"
                    @change="toggleSelectAll"
                  />
                </th>
                <th class="px-3 py-2.5 font-medium">
                  <button
                    type="button"
                    class="inline-flex items-center gap-1 font-medium transition hover:text-[hsl(var(--foreground))] cursor-pointer"
                    :class="sortBy === 'name' ? 'text-[hsl(var(--foreground))]' : ''"
                    @click="toggleSort('name')"
                  >
                    <span>名称</span>
                    <ArrowUp v-if="sortBy === 'name' && sortOrder === 'asc'" class="h-3 w-3 text-[hsl(var(--primary))]" />
                    <ArrowDown v-else-if="sortBy === 'name' && sortOrder === 'desc'" class="h-3 w-3 text-[hsl(var(--primary))]" />
                    <ArrowUpDown v-else class="h-3 w-3 opacity-45" />
                  </button>
                </th>
                <th class="hidden px-3 py-2.5 font-medium sm:table-cell">大小</th>
                <th class="hidden px-3 py-2.5 font-medium md:table-cell">
                  <button
                    type="button"
                    class="inline-flex items-center gap-1 font-medium transition hover:text-[hsl(var(--foreground))] cursor-pointer"
                    :class="sortBy === 'updated_at' ? 'text-[hsl(var(--foreground))]' : ''"
                    @click="toggleSort('updated_at')"
                  >
                    <span>更新时间</span>
                    <ArrowUp v-if="sortBy === 'updated_at' && sortOrder === 'asc'" class="h-3 w-3 text-[hsl(var(--primary))]" />
                    <ArrowDown v-else-if="sortBy === 'updated_at' && sortOrder === 'desc'" class="h-3 w-3 text-[hsl(var(--primary))]" />
                    <ArrowUpDown v-else class="h-3 w-3 opacity-45" />
                  </button>
                </th>
                <th class="px-3 py-2.5 text-right font-medium">操作</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-[hsl(var(--border)/0.5)]">
              <tr
                v-for="entry in displayEntries"
                :key="entry.path"
                class="transition hover:bg-[hsl(var(--muted)/0.35)]"
                :class="selectedSet.has(entry.path) ? 'bg-[hsl(var(--primary)/0.07)]' : ''"
              >
                <td class="px-3 py-2.5">
                  <input
                    type="checkbox"
                    class="h-3.5 w-3.5 accent-[hsl(var(--primary))] cursor-pointer"
                    :checked="selectedSet.has(entry.path)"
                    @change="toggleSelect(entry)"
                  />
                </td>
                <td class="max-w-[440px] px-3 py-2.5">
                  <button
                    type="button"
                    class="flex max-w-full items-center gap-2 text-left"
                    :class="entry.is_dir ? 'font-semibold text-[hsl(var(--foreground))] hover:text-[hsl(var(--primary))] cursor-pointer' : 'text-[hsl(var(--foreground))] cursor-default'"
                    @click="entry.is_dir && $event.detail < 2 && loadDir(false, entry.path)"
                  >
                    <Folder v-if="entry.is_dir" class="h-4 w-4 shrink-0 text-amber-500" />
                    <FileIcon v-else class="h-4 w-4 shrink-0 text-[hsl(var(--muted-foreground))]" />
                    <div class="min-w-0">
                      <div class="truncate">{{ entry.name }}</div>
                      <div v-if="deepSearchMode" class="truncate text-[10.5px] text-[hsl(var(--muted-foreground))]">{{ entry.path }}</div>
                    </div>
                  </button>
                </td>
                <td class="hidden whitespace-nowrap px-3 py-2.5 text-[hsl(var(--muted-foreground))] sm:table-cell">
                  {{ entry.is_dir ? (entry.children_count != null ? `${entry.children_count} 项` : '目录') : formatBytes(entry.size) }}
                </td>
                <td class="hidden whitespace-nowrap px-3 py-2.5 text-[11px] text-[hsl(var(--muted-foreground))] md:table-cell">
                  {{ entry.updated_at ? formatTime(entry.updated_at) : '-' }}
                </td>
                <td class="whitespace-nowrap px-3 py-2.5 text-right">
                  <div v-if="canWrite" class="inline-flex items-center gap-1">
                    <button
                      type="button"
                      class="rounded-lg border border-[hsl(var(--border))] px-2 py-1 text-[11px] hover:bg-[hsl(var(--accent))] cursor-pointer disabled:opacity-45 disabled:cursor-not-allowed"
                      :disabled="isDirWriteLocked"
                      :title="isDirWriteLocked ? '后台正在写入当前目录，完成后自动解锁' : (entry.is_dir ? '一键整理整个文件夹内所有视频（支持自定义模板/综艺重编）' : '手动整理该文件')"
                      @click="openOrganizeForEntries([entry])"
                    >
                      <Wand2 class="mr-0.5 inline h-3 w-3 text-[hsl(var(--primary))]" />
                      整理
                    </button>
                    <button
                      type="button"
                      class="rounded-lg border border-[hsl(var(--border))] px-2 py-1 text-[11px] hover:bg-[hsl(var(--accent))] cursor-pointer"
                      :title="entry.is_dir ? '一键刮削该文件夹（支持搜 TMDB 强绑定）' : '手动刮削该文件'"
                      @click="openScrapeForEntries([entry])"
                    >
                      <Sparkles class="mr-0.5 inline h-3 w-3 text-amber-500" />
                      刮削
                    </button>
                    <button
                      type="button"
                      class="rounded-lg border border-[hsl(var(--border))] p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] cursor-pointer disabled:opacity-45 disabled:cursor-not-allowed"
                      :disabled="isDirWriteLocked"
                      :title="isDirWriteLocked ? '后台正在写入当前目录，完成后自动解锁' : '重命名'"
                      @click="handleRename(entry)"
                    >
                      <Pencil class="h-3.5 w-3.5" />
                    </button>
                    <button
                      v-if="entry.from_cache"
                      type="button"
                      class="rounded-lg border border-[hsl(var(--border))] p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] cursor-pointer"
                      title="若已在外部网盘删除，可点此清理幽灵缓存"
                      @click="handleEvictGhost(entry)"
                    >
                      <Eraser class="h-3.5 w-3.5" />
                    </button>
                    <button
                      type="button"
                      class="rounded-lg border border-[hsl(var(--border))] p-1 text-rose-500 hover:bg-rose-500/10 cursor-pointer disabled:opacity-45 disabled:cursor-not-allowed"
                      :disabled="isDirWriteLocked"
                      :title="isDirWriteLocked ? '后台正在写入当前目录，完成后自动解锁' : '删除 / 防复活清理'"
                      @click="openDeleteForEntries([entry])"
                    >
                      <Trash2 class="h-3.5 w-3.5" />
                    </button>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
          </div>
        </div>
        </div>

        <!-- 底部多选悬浮操作栏（文件 + 文件夹均可批量整理 / 刮削 / 三档删除） -->
        <div
          v-if="canWrite && selectedEntries.length > 0"
          class="fixed bottom-[calc(78px+env(safe-area-inset-bottom,0px))] left-1/2 z-40 flex w-[calc(100%-1.5rem)] max-w-xl -translate-x-1/2 flex-wrap items-center justify-center gap-2 rounded-2xl border border-[hsl(var(--primary)/0.45)] bg-[hsl(var(--card)/0.95)] px-3.5 py-2 shadow-xl backdrop-blur-md md:bottom-6 md:w-auto md:max-w-none md:rounded-full md:px-4"
        >
          <span class="text-xs font-semibold">已选 {{ selectedEntries.length }} 项</span>
          <Button
            size="sm"
            variant="outline"
            class="h-7 rounded-full text-xs"
            :disabled="isDirWriteLocked"
            @click="openOrganizeForEntries(displayEntries.filter((e) => selectedSet.has(e.path)))"
          >
            <Wand2 class="mr-1 h-3.5 w-3.5" />
            手动整理
          </Button>
          <Button
            size="sm"
            variant="outline"
            class="h-7 rounded-full text-xs"
            :disabled="isDirWriteLocked"
            @click="openScrapeForEntries(displayEntries.filter((e) => selectedSet.has(e.path)))"
          >
            <Sparkles class="mr-1 h-3.5 w-3.5 text-amber-500" />
            手动刮削
          </Button>
          <Button
            size="sm"
            variant="destructive"
            class="h-7 rounded-full text-xs"
            :disabled="isDirWriteLocked"
            @click="openDeleteForEntries(selectedEntries)"
          >
            <Trash2 class="mr-1 h-3.5 w-3.5" />
            三档删除
          </Button>
          <button
            type="button"
            class="rounded-full p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] cursor-pointer"
            @click="selectedEntries = []"
          >
            <X class="h-3.5 w-3.5" />
          </button>
        </div>
      </PageFrame>
    </div>

    <!-- 整理冗余区居中宽弹窗（与「手动整理」同款圆角毛玻璃格局，宽幅完整展示 6 列表格，兼容 ?tab=redundant） -->
    <BaseModal
      :open="Boolean(redundantDrawerOpen)"
      hide-header
      width="max-w-5xl"
      z-class="z-[84]"
      content-class="border border-[hsl(var(--border)/0.75)]"
      @close="closeRedundantDrawer"
    >
          <div class="flex items-start justify-between gap-3 border-b border-[hsl(var(--border)/0.45)] px-4 py-3.5 sm:px-5 sm:py-4">
            <div class="min-w-0 flex-1">
              <div class="flex flex-wrap items-center gap-1.5 sm:gap-2">
                <span class="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-xl bg-[hsl(var(--primary)/0.14)] text-[hsl(var(--primary))] ring-1 ring-[hsl(var(--primary)/0.22)]">
                  <Archive class="h-3.5 w-3.5" />
                </span>
                <h3 class="text-[15px] font-semibold tracking-tight text-[hsl(var(--foreground))] sm:text-base">整理冗余区</h3>
                <span class="rounded-full border border-[hsl(var(--border)/0.55)] bg-[hsl(var(--muted)/0.6)] px-2 py-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                  洗版 / 重复隔离台账
                </span>
              </div>
              <p class="mt-1 truncate text-[11.5px] text-[hsl(var(--muted-foreground))] sm:text-xs">
                集中管理监控整理在洗版替换或重复判定时移入隔离目录（{{ redundantRoot }}）的旧版本文件，支持一键还原或按天数批量清理
              </p>
            </div>
            <button
              type="button"
              aria-label="关闭弹窗"
              class="shrink-0 rounded-full border border-[hsl(var(--border)/0.45)] bg-[hsl(var(--background)/0.45)] p-1.5 text-[hsl(var(--muted-foreground))] backdrop-blur-md transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] active:scale-95 cursor-pointer"
              @click="closeRedundantDrawer"
            >
              <X class="h-4 w-4" />
            </button>
          </div>

          <div class="flex-1 overflow-y-auto overscroll-contain px-4 py-3.5 sm:px-5 sm:py-4">
            <RedundantSection @settings-updated="loadRedundantSummary" />
          </div>

          <div class="flex items-center justify-between gap-2 border-t border-[hsl(var(--border)/0.45)] bg-[hsl(var(--muted)/0.25)] px-4 py-3 sm:px-5">
            <span class="text-[11px] text-[hsl(var(--muted-foreground))]">按 Esc 或点击遮罩可关闭</span>
            <Button variant="outline" size="sm" class="h-8 rounded-full px-4 text-xs" @click="closeRedundantDrawer">
              关闭
            </Button>
          </div>
        </BaseModal>

    <!-- 整理历史 / 一键回滚居中宽弹窗（与「手动整理」同款圆角毛玻璃格局，云盘 + 本地 + 兼容旧批次） -->
    <BaseModal
      :open="Boolean(historyDrawerOpen)"
      hide-header
      width="max-w-[740px]"
      z-class="z-[82]"
      content-class="border border-[hsl(var(--border)/0.75)]"
      @close="closeHistoryDrawer"
    >
          <div class="flex items-start justify-between gap-3 border-b border-[hsl(var(--border)/0.45)] px-4 py-3.5 sm:px-5 sm:py-4">
            <div class="min-w-0 flex-1">
              <div class="flex flex-wrap items-center gap-1.5 sm:gap-2">
                <span class="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-xl bg-[hsl(var(--primary)/0.14)] text-[hsl(var(--primary))] ring-1 ring-[hsl(var(--primary)/0.22)]">
                  <History class="h-3.5 w-3.5" />
                </span>
                <h3 class="text-[15px] font-semibold tracking-tight text-[hsl(var(--foreground))] sm:text-base">整理历史与一键回滚</h3>
                <span class="rounded-full border border-[hsl(var(--border)/0.55)] bg-[hsl(var(--muted)/0.6)] px-2 py-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                  云盘 + 本地
                </span>
              </div>
              <p class="mt-1 text-[11.5px] text-[hsl(var(--muted-foreground))] sm:text-xs">
                展示手动整理与旧版批量重整批次，可按批一键回滚或重试剩余项；自动监控整理与追剧转存如需调整，请前往「整理记录」发起重整。
              </p>
            </div>
            <button
              type="button"
              aria-label="关闭弹窗"
              class="shrink-0 rounded-full border border-[hsl(var(--border)/0.45)] bg-[hsl(var(--background)/0.45)] p-1.5 text-[hsl(var(--muted-foreground))] backdrop-blur-md transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] active:scale-95 cursor-pointer"
              @click="closeHistoryDrawer"
            >
              <X class="h-4 w-4" />
            </button>
          </div>

          <div class="flex-1 overflow-y-auto overscroll-contain px-4 py-3.5 space-y-3 sm:px-5 sm:py-4">
            <div v-if="batchesLoading" class="flex items-center justify-center py-12 text-xs text-[hsl(var(--muted-foreground))]">
              <Loader2 class="mr-2 h-4 w-4 animate-spin" />
              加载最近整理批次...
            </div>
            <div v-else-if="!batches.length" class="rounded-xl border border-dashed border-[hsl(var(--border))] py-12 text-center text-xs text-[hsl(var(--muted-foreground))]">
              暂无可回滚的手动整理或批量重整记录
            </div>
            <div
              v-for="b in batches"
              :key="`${b.source_module}-${b.batch_id}`"
              class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3.5 space-y-2 text-xs"
            >
              <div class="flex items-start justify-between gap-2">
                <div class="min-w-0 space-y-1">
                  <div class="flex flex-wrap items-center gap-1.5">
                    <span class="font-mono text-[11px] font-semibold text-[hsl(var(--foreground))]">#{{ b.batch_id }}</span>
                    <span
                      class="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[10.5px] font-medium"
                      :class="
                        b.storage_kind === 'cloud'
                          ? 'bg-sky-500/15 text-sky-700 dark:text-sky-300'
                          : 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                      "
                    >
                      <Cloud v-if="b.storage_kind === 'cloud'" class="h-3 w-3" />
                      <HardDrive v-else class="h-3 w-3" />
                      {{ b.source_label }}
                    </span>
                    <span v-if="b.rolled_back" class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
                      已回滚
                    </span>
                    <span v-else-if="b.rollback_partial" class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[10px] font-medium text-amber-700 dark:text-amber-300">
                      部分已回滚（剩余 {{ b.remaining_count ?? 0 }}）
                    </span>
                  </div>
                  <div class="text-[hsl(var(--foreground))]">{{ b.summary }}</div>
                  <div class="text-[11px] text-[hsl(var(--muted-foreground))]">
                    {{ b.created_at ? formatTime(b.created_at) : '-' }} · 可回滚变更 {{ b.move_count }} 条
                  </div>
                </div>

                <Button
                  v-if="b.can_rollback"
                  type="button"
                  variant="outline"
                  size="sm"
                  class="h-7 shrink-0 text-[11px]"
                  :disabled="rollingBackId !== null"
                  @click="handleRollbackBatch(b)"
                >
                  <Loader2 v-if="rollingBackId === b.batch_id" class="mr-1 h-3 w-3 animate-spin" />
                  <RotateCcw v-else class="mr-1 h-3 w-3" />
                  {{ b.rollback_partial ? `重试失败项（${b.remaining_count ?? 0}）` : '一键回滚' }}
                </Button>
              </div>

              <div v-if="(b.moves?.length || b.sample_moves.length)" class="space-y-1 rounded-lg bg-[hsl(var(--muted)/0.35)] px-2.5 py-2 text-[11px]">
                <div
                  v-for="(mv, i) in (expandedBatchIds[`${b.source_module}-${b.batch_id}`] ? (b.moves || b.sample_moves) : b.sample_moves)"
                  :key="i"
                  class="space-y-0.5"
                >
                  <div class="flex items-center gap-1.5 truncate text-[hsl(var(--muted-foreground))]">
                    <span v-if="mv.rolled_back" class="shrink-0 rounded bg-emerald-500/15 px-1 text-[10px] text-emerald-600 dark:text-emerald-400">已回退</span>
                    <span v-else-if="mv.rollback_error" class="shrink-0 rounded bg-rose-500/15 px-1 text-[10px] text-rose-600 dark:text-rose-400">失败</span>
                    <span class="truncate">{{ mv.origin_path }} → <span class="text-[hsl(var(--foreground))]">{{ mv.target_path }}</span></span>
                  </div>
                  <div v-if="mv.rollback_error" class="pl-2 text-[10.5px] text-rose-600 dark:text-rose-400">
                    原因：{{ mv.rollback_error }}
                  </div>
                </div>
                <button
                  v-if="(b.moves?.length || 0) > b.sample_moves.length"
                  type="button"
                  class="mt-1 text-[11px] font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
                  @click="toggleExpandBatch(`${b.source_module}-${b.batch_id}`)"
                >
                  {{ expandedBatchIds[`${b.source_module}-${b.batch_id}`] ? '收起明细' : `展开全部 ${b.moves?.length} 条明细` }}
                </button>
              </div>
            </div>
          </div>

          <div class="flex items-center justify-between gap-2 border-t border-[hsl(var(--border)/0.45)] bg-[hsl(var(--muted)/0.25)] px-4 py-3 sm:px-5">
            <Button variant="outline" size="sm" class="h-8 rounded-full px-4 text-xs" @click="closeHistoryDrawer">
              关闭
            </Button>
            <Button variant="outline" size="sm" class="h-8 rounded-full px-3.5 text-xs" :disabled="batchesLoading" @click="loadBatches">
              <RefreshCw class="mr-1 h-3.5 w-3.5" :class="{ 'animate-spin': batchesLoading }" />
              刷新批次
            </Button>
          </div>
        </BaseModal>

    <ManualOrganizeDrawer
      v-model:open="organizeDrawerOpen"
      :context="organizeContext"
      @applied="loadDir(activeSource?.storage_kind === 'cloud')"
      @async-started="handleAsyncOrganizeStarted"
    />
    <ManualScrapeDialog
      v-model:open="scrapeDialogOpen"
      :context="scrapeContext"
    />
    <ThoroughDeleteDialog
      v-model:open="deleteDialogOpen"
      :target="deleteTarget"
      @deleted="loadDir(false)"
    />
  </div>
</template>
