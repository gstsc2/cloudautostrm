<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import {
  AlertTriangle,
  ArrowLeft,
  ArrowRight,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  FolderOpen,
  FolderSync,
  Globe,
  HardDrive,
  History,
  Pause,
  Play,
  RefreshCw,
  RotateCcw,
  Search,
  ShieldCheck,
  X,
} from 'lucide-vue-next'
import {
  browseStrmMigrateDirs,
  cancelStrmPlatformMigratePreviewJob,
  fetchActiveStrmPlatformMigrateJob,
  fetchActiveStrmPlatformMigratePreviewJob,
  fetchStrmPlatformMigratePreviewJob,
  pauseStrmPlatformMigrateJob,
  rollbackStrmPlatformMigrate,
  submitStrmPlatformMigrateJob,
  submitStrmPlatformMigratePreviewJob,
  type StrmMigrateDirEntry,
  type StrmPlatformMigrateBackupItem,
  type StrmPlatformMigrateJob,
  type StrmPlatformMigratePreviewJob,
  type StrmPlatformMigratePreviewResult,
} from '@/api/dl302'
import { useToast } from '@/composables/useToast'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { formatBytes } from '@/lib/capacity'

const props = defineProps<{
  canWrite: boolean
  defaultStrmRootDir: string
  accounts: Array<{ id: number; name: string; drive_type: string }>
  prefixMismatch?: boolean
}>()

const emit = defineEmits<{
  (e: 'migrated'): void
}>()

const router = useRouter()
const { toast } = useToast()
const { confirm } = useConfirmDialog()

const SCENARIO_STORAGE_KEY = 'cloudautostrm_platform_migrate_scenario'
type MigrateScenario = 'rewrite_strm' | 'import_metadata' | 'prefix_only'

function loadInitialScenario(): MigrateScenario {
  try {
    const saved = window.sessionStorage.getItem(SCENARIO_STORAGE_KEY)
    if (saved === 'rewrite_strm' || saved === 'import_metadata' || saved === 'prefix_only') {
      return saved
    }
  } catch {
    // ignore storage unavailable
  }
  return props.prefixMismatch ? 'prefix_only' : 'rewrite_strm'
}

const scenario = ref<MigrateScenario>(loadInitialScenario())
watch(scenario, (val) => {
  try {
    window.sessionStorage.setItem(SCENARIO_STORAGE_KEY, val)
  } catch {
    // ignore storage unavailable
  }
})

// --- Mode 1: 原地改写 .strm（保 NFO/海报） ---
const rewriteForm = reactive({
  target_dir: props.defaultStrmRootDir || '/strm',
  account_id: '' as string,
  backup: true,
  auto_queue_missing_nfo: true,
  prune_orphan_strm: false,
  strip_prefix: '',
  prepend_prefix: '',
})
const rewriteAdvancedOpen = ref(false)
const rewriteSubmittingPreview = ref(false)
const rewritePreview = ref<StrmPlatformMigratePreviewResult | null>(null)

// --- Mode 2: 从旧目录只读导入 NFO/海报/字幕 ---
const importForm = reactive({
  source_dir: '',
  target_dir: props.defaultStrmRootDir || '/strm',
  only_matched_strm_dirs: true,
  overwrite_existing: false,
  transfer_mode: 'auto' as 'auto' | 'copy',
  auto_queue_missing_nfo: true,
  prune_orphan_strm: false,
  strip_prefix: '',
  prepend_prefix: '',
})
const importAdvancedOpen = ref(false)
const importSubmittingPreview = ref(false)
const importPreview = ref<StrmPlatformMigratePreviewResult | null>(null)
const unmatchedPanelOpen = ref(false)

// --- Async preview job (live progress + cancel + refresh auto-resume) ---
const activePreviewJob = ref<StrmPlatformMigratePreviewJob | null>(null)
const cancellingPreview = ref(false)
const previewRestoredFromRefresh = ref(false)

const isPreviewRunning = computed(() => Boolean(activePreviewJob.value && !activePreviewJob.value.finished))
const rewritePreviewing = computed(
  () => rewriteSubmittingPreview.value || Boolean(isPreviewRunning.value && activePreviewJob.value?.mode === 'rewrite_strm'),
)
const importPreviewing = computed(
  () => importSubmittingPreview.value || Boolean(isPreviewRunning.value && activePreviewJob.value?.mode === 'import_metadata'),
)

watch(
  () => props.defaultStrmRootDir,
  (val) => {
    const clean = String(val || '').trim()
    if (!clean) return
    if (!rewriteForm.target_dir) rewriteForm.target_dir = clean
    if (!importForm.target_dir) importForm.target_dir = clean
  },
)

// --- Active background job & backups ---
const activeJob = ref<StrmPlatformMigrateJob | null>(null)
const backups = ref<StrmPlatformMigrateBackupItem[]>([])
const submitting = ref(false)
const pausing = ref(false)
const rollingBackName = ref<string | null>(null)

let pollTimer: number | null = null
let pollInFlight = false
let pollAbort: AbortController | null = null
let lastFinishedNotifiedId = ''

let previewPollTimer: number | null = null
let previewPollInFlight = false
let previewPollAbort: AbortController | null = null
let lastPreviewNotifiedId = ''
let disposed = false

function stopPolling() {
  if (pollTimer !== null) {
    window.clearTimeout(pollTimer)
    pollTimer = null
  }
  if (pollAbort) {
    pollAbort.abort()
    pollAbort = null
  }
}

function stopPreviewPolling() {
  if (previewPollTimer !== null) {
    window.clearTimeout(previewPollTimer)
    previewPollTimer = null
  }
  if (previewPollAbort) {
    previewPollAbort.abort()
    previewPollAbort = null
  }
}

function hydrateFormFromPreviewJob(job: StrmPlatformMigratePreviewJob, forceFill = false) {
  const p = job.params
  if (!p) return
  if (job.mode === 'rewrite_strm') {
    if (p.target_dir && (forceFill || !rewriteForm.target_dir)) rewriteForm.target_dir = p.target_dir
    if (forceFill) {
      rewriteForm.strip_prefix = p.strip_prefix || ''
      rewriteForm.prepend_prefix = p.prepend_prefix || ''
      if (typeof p.auto_queue_missing_nfo === 'boolean') rewriteForm.auto_queue_missing_nfo = p.auto_queue_missing_nfo
      if (typeof p.prune_orphan_strm === 'boolean') rewriteForm.prune_orphan_strm = p.prune_orphan_strm
      if (p.account_ids?.length) rewriteForm.account_id = String(p.account_ids[0])
    }
  } else if (job.mode === 'import_metadata') {
    if (p.source_dir && (forceFill || !importForm.source_dir)) importForm.source_dir = p.source_dir
    if (p.target_dir && (forceFill || !importForm.target_dir || importForm.target_dir === (props.defaultStrmRootDir || '/strm'))) {
      importForm.target_dir = p.target_dir
    }
    if (forceFill) {
      importForm.strip_prefix = p.strip_prefix || ''
      importForm.prepend_prefix = p.prepend_prefix || ''
      if (p.strip_prefix || p.prepend_prefix) importAdvancedOpen.value = true
      if (typeof p.only_matched_strm_dirs === 'boolean') importForm.only_matched_strm_dirs = p.only_matched_strm_dirs
      if (typeof p.overwrite_existing === 'boolean') importForm.overwrite_existing = p.overwrite_existing
      if (p.transfer_mode === 'auto' || p.transfer_mode === 'copy') importForm.transfer_mode = p.transfer_mode
      if (typeof p.auto_queue_missing_nfo === 'boolean') importForm.auto_queue_missing_nfo = p.auto_queue_missing_nfo
      if (typeof p.prune_orphan_strm === 'boolean') importForm.prune_orphan_strm = p.prune_orphan_strm
    }
  }
}

function applyFinishedPreviewJob(job: StrmPlatformMigratePreviewJob, notifyToast: boolean) {
  if (job.status === 'completed' && job.result) {
    if (job.mode === 'rewrite_strm') {
      rewritePreview.value = job.result
    } else if (job.mode === 'import_metadata') {
      importPreview.value = job.result
      unmatchedPanelOpen.value = false
    }
    if (notifyToast && job.job_id !== lastPreviewNotifiedId) {
      lastPreviewNotifiedId = job.job_id
      toast.success(job.mode === 'rewrite_strm' ? '预演匹配分析已完成' : '目录对齐与体积预演已完成')
    }
  } else if (job.status === 'failed' && notifyToast && job.job_id !== lastPreviewNotifiedId) {
    lastPreviewNotifiedId = job.job_id
    toast.error(job.error || job.message || '预演分析失败')
  } else if (job.status === 'cancelled' && notifyToast && job.job_id !== lastPreviewNotifiedId) {
    lastPreviewNotifiedId = job.job_id
    toast.info('已取消预演分析')
  }
}

async function pollPreviewJob(jobId: string, silentOnInit = false) {
  if (disposed || previewPollInFlight) return
  previewPollInFlight = true
  previewPollAbort = new AbortController()
  let scheduleNext = false
  try {
    const res = await fetchStrmPlatformMigratePreviewJob(jobId, previewPollAbort.signal)
    if (disposed) return
    const job = res.job
    activePreviewJob.value = job
    if (!job.finished) {
      scheduleNext = true
    } else {
      previewRestoredFromRefresh.value = false
      applyFinishedPreviewJob(job, !silentOnInit)
    }
  } catch (e: any) {
    if (!disposed && e?.name !== 'CanceledError' && e?.name !== 'AbortError') {
      const code = e?.response?.status
      if (code === 404) {
        activePreviewJob.value = null
      } else {
        scheduleNext = true
      }
    }
  } finally {
    previewPollInFlight = false
    if (scheduleNext && !disposed) {
      previewPollTimer = window.setTimeout(() => {
        void pollPreviewJob(jobId, false)
      }, 600)
    }
  }
}

async function resumeActivePreviewState() {
  if (disposed) return
  try {
    const res = await fetchActiveStrmPlatformMigratePreviewJob()
    if (disposed) return
    const latestRewrite = res.latest_by_mode?.rewrite_strm
    const latestImport = res.latest_by_mode?.import_metadata
    if (latestRewrite?.result) {
      rewritePreview.value = latestRewrite.result
      hydrateFormFromPreviewJob(latestRewrite, false)
    }
    if (latestImport?.result) {
      importPreview.value = latestImport.result
      hydrateFormFromPreviewJob(latestImport, false)
    }
    if (res.job && !res.job.finished) {
      activePreviewJob.value = res.job
      previewRestoredFromRefresh.value = true
      hydrateFormFromPreviewJob(res.job, true)
      if (res.job.mode === 'rewrite_strm' || res.job.mode === 'import_metadata') {
        scenario.value = res.job.mode
      }
      stopPreviewPolling()
      void pollPreviewJob(res.job.job_id, false)
    }
  } catch {
    // 刷新恢复静默失败不打扰用户
  }
}

async function pollActiveState(silentFinishToast = false) {
  if (disposed || pollInFlight) return
  pollInFlight = true
  pollAbort = new AbortController()
  try {
    const res = await fetchActiveStrmPlatformMigrateJob(pollAbort.signal)
    if (disposed) return
    const prevRunning = Boolean(activeJob.value && !activeJob.value.finished)
    activeJob.value = res.job || null
    backups.value = res.backups || []
    if (res.job && !res.job.finished) {
      if (silentFinishToast && (res.job.mode === 'rewrite_strm' || res.job.mode === 'import_metadata')) {
        scenario.value = res.job.mode
      }
      pollTimer = window.setTimeout(() => {
        void pollActiveState(false)
      }, 1400)
    } else if (res.job && res.job.finished && prevRunning && !silentFinishToast && res.job.job_id !== lastFinishedNotifiedId) {
      lastFinishedNotifiedId = res.job.job_id
      if (res.job.status === 'failed') {
        toast.error(res.job.message || '跨平台迁移执行失败')
      } else if (res.job.paused) {
        toast.info(res.job.message || '跨平台迁移已安全暂停')
      } else {
        toast.success(res.job.message || '跨平台迁移已完成')
        emit('migrated')
      }
    }
  } catch {
    // 轮询瞬断或取消静默忽略，避免打扰
  } finally {
    pollInFlight = false
  }
}

onMounted(() => {
  disposed = false
  void pollActiveState(true)
  void resumeActivePreviewState()
})

onBeforeUnmount(() => {
  disposed = true
  stopPolling()
  stopPreviewPolling()
})

const isJobRunning = computed(() => Boolean(activeJob.value && !activeJob.value.finished))

function formatEta(sec?: number | null): string {
  if (sec === null || sec === undefined || sec <= 0) return ''
  if (sec < 60) return `约 ${sec} 秒`
  const mins = Math.floor(sec / 60)
  const rem = sec % 60
  return rem > 0 ? `约 ${mins} 分 ${rem} 秒` : `约 ${mins} 分钟`
}

function previewStageLabel(job: StrmPlatformMigratePreviewJob): string {
  if (job.status === 'failed') return '预演分析失败'
  if (job.status === 'cancelled') return '预演已取消'
  if (job.status === 'completed') return '预演分析完成'
  const idx = job.stage_index || 1
  const total = job.stage_total || 3
  if (job.stage === 'scanning_target') {
    return `阶段 ${idx}/${total} · 扫描目标 STRM 目录`
  }
  if (job.stage === 'scanning_source') {
    return job.mode === 'rewrite_strm'
      ? `阶段 ${idx}/${total} · 匹配网盘本地目录缓存`
      : `阶段 ${idx}/${total} · 扫描旧平台源目录`
  }
  if (job.stage === 'analyzing') {
    return job.mode === 'rewrite_strm'
      ? `阶段 ${idx}/${total} · 核算孤儿与缺失 NFO`
      : `阶段 ${idx}/${total} · 计算目录对齐与体积`
  }
  return '预演准备中...'
}

// --- Async preview handlers ---
async function handlePreviewRewrite() {
  rewriteSubmittingPreview.value = true
  previewRestoredFromRefresh.value = false
  try {
    const accIds = rewriteForm.account_id ? [Number(rewriteForm.account_id)] : undefined
    const res = await submitStrmPlatformMigratePreviewJob({
      mode: 'rewrite_strm',
      target_dir: rewriteForm.target_dir.trim() || props.defaultStrmRootDir || '/strm',
      account_ids: accIds,
      strip_prefix: rewriteForm.strip_prefix.trim() || undefined,
      prepend_prefix: rewriteForm.prepend_prefix.trim() || undefined,
      auto_queue_missing_nfo: rewriteForm.auto_queue_missing_nfo,
      prune_orphan_strm: rewriteForm.prune_orphan_strm,
    })
    activePreviewJob.value = res.job
    stopPreviewPolling()
    if (res.job.finished) {
      applyFinishedPreviewJob(res.job, true)
    } else {
      void pollPreviewJob(res.job.job_id, false)
    }
  } catch (e: any) {
    toast.error(e?.response?.data?.message || e?.message || '启动预演匹配失败')
  } finally {
    rewriteSubmittingPreview.value = false
  }
}

async function handlePreviewImport() {
  if (!importForm.source_dir.trim()) {
    toast.error('请先选择旧平台源目录（例如 /media/115）')
    return
  }
  importSubmittingPreview.value = true
  previewRestoredFromRefresh.value = false
  try {
    const res = await submitStrmPlatformMigratePreviewJob({
      mode: 'import_metadata',
      source_dir: importForm.source_dir.trim(),
      target_dir: importForm.target_dir.trim() || props.defaultStrmRootDir || '/strm',
      only_matched_strm_dirs: importForm.only_matched_strm_dirs,
      overwrite_existing: importForm.overwrite_existing,
      transfer_mode: importForm.transfer_mode,
      strip_prefix: importForm.strip_prefix.trim() || undefined,
      prepend_prefix: importForm.prepend_prefix.trim() || undefined,
      auto_queue_missing_nfo: importForm.auto_queue_missing_nfo,
      prune_orphan_strm: importForm.prune_orphan_strm,
    })
    activePreviewJob.value = res.job
    stopPreviewPolling()
    if (res.job.finished) {
      applyFinishedPreviewJob(res.job, true)
    } else {
      void pollPreviewJob(res.job.job_id, false)
    }
  } catch (e: any) {
    toast.error(e?.response?.data?.message || e?.message || '启动目录对齐预演失败')
  } finally {
    importSubmittingPreview.value = false
  }
}

async function handleCancelPreview() {
  if (!activePreviewJob.value || activePreviewJob.value.finished || cancellingPreview.value) return
  cancellingPreview.value = true
  try {
    const res = await cancelStrmPlatformMigratePreviewJob(activePreviewJob.value.job_id)
    activePreviewJob.value = res.job
    toast.info(res.message || '已请求取消预演分析')
  } catch (e: any) {
    toast.error(e?.response?.data?.message || e?.message || '取消预演失败')
  } finally {
    cancellingPreview.value = false
  }
}

function applyUnmatchedStripPrefix(prefix: string) {
  if (!prefix || prefix === '(根目录)') return
  importAdvancedOpen.value = true
  importForm.strip_prefix = prefix
  toast.info(`已填入剥离前缀「${prefix}」，正在重新预演目录对齐...`)
  void handlePreviewImport()
}

// --- Start async jobs ---
async function handleStartRewrite() {
  if (!props.canWrite) return
  const willCount = rewritePreview.value?.counts?.will_rewrite ?? 0
  const orphanCount = rewritePreview.value?.counts?.orphan_strm_count ?? 0
  const missingNfoCount = rewritePreview.value?.counts?.missing_nfo_dirs ?? 0
  const ok = await confirm({
    title: '确认原地改写存量 .strm 播放地址？',
    description:
      `目标目录：${rewriteForm.target_dir || props.defaultStrmRootDir}\n` +
      (rewritePreview.value ? `预计改写 ${willCount} 个 .strm（命中率 ${rewritePreview.value.hit_rate_percent ?? 0}%）。\n` : '') +
      (rewriteForm.prune_orphan_strm
        ? `已勾选清理失联孤儿 .strm（预计 ${orphanCount} 个）及空作品文件夹，删前自动 ZIP 备份支持回滚。\n`
        : '系统仅修改匹配成功的 .strm 首行，绝不删除任何 .nfo、海报、字幕或未匹配文件。\n') +
      (rewriteForm.auto_queue_missing_nfo
        ? `完成后将自动排队 TMDB 后台补全缺失 NFO 的作品${missingNfoCount ? `（预计 ${missingNfoCount} 个目录）` : ''}。`
        : ''),
    confirmText: '开始原地改写',
  })
  if (!ok) return

  submitting.value = true
  try {
    const accIds = rewriteForm.account_id ? [Number(rewriteForm.account_id)] : undefined
    const res = await submitStrmPlatformMigrateJob({
      mode: 'rewrite_strm',
      target_dir: rewriteForm.target_dir.trim() || props.defaultStrmRootDir || '/strm',
      account_ids: accIds,
      strip_prefix: rewriteForm.strip_prefix.trim() || undefined,
      prepend_prefix: rewriteForm.prepend_prefix.trim() || undefined,
      backup: rewriteForm.backup,
      auto_queue_missing_nfo: rewriteForm.auto_queue_missing_nfo,
      prune_orphan_strm: rewriteForm.prune_orphan_strm,
    })
    activeJob.value = res.job
    toast.info(res.message || '跨平台原地改写已启动')
    stopPolling()
    void pollActiveState(false)
  } catch (e: any) {
    toast.error(e?.response?.data?.message || e?.message || '启动改写任务失败')
  } finally {
    submitting.value = false
  }
}

async function handleStartImport() {
  if (!props.canWrite) return
  if (!importForm.source_dir.trim()) {
    toast.error('请先选择旧平台源目录（例如 /media/115）')
    return
  }
  const willCount = importPreview.value?.counts?.will_import
  const orphanCount = importPreview.value?.counts?.orphan_strm_count ?? 0
  const missingNfoCount = importPreview.value?.counts?.missing_nfo_dirs ?? 0
  const ok = await confirm({
    title: '确认导入旧平台本地 NFO / 海报 / 字幕？',
    description:
      `源目录（严格只读）：${importForm.source_dir}\n` +
      `目标目录：${importForm.target_dir || props.defaultStrmRootDir}\n` +
      (typeof willCount === 'number' ? `待导入 ${willCount} 个元数据文件（${formatBytes(importPreview.value?.counts?.total_bytes || 0)}）。\n` : '') +
      '源目录严格只读零修改；' +
      (importForm.prune_orphan_strm ? `将同步备份并清理目标目录失联孤儿 .strm（预计 ${orphanCount} 个）及空作品目录；` : '绝不删除目标已有 .strm；') +
      (importForm.auto_queue_missing_nfo ? `导入后自动排队 TMDB 补全缺 NFO 作品${missingNfoCount ? `（约 ${missingNfoCount} 个目录）` : ''}。` : ''),
    confirmText: '开始一键导入',
  })
  if (!ok) return

  submitting.value = true
  try {
    const res = await submitStrmPlatformMigrateJob({
      mode: 'import_metadata',
      source_dir: importForm.source_dir.trim(),
      target_dir: importForm.target_dir.trim() || props.defaultStrmRootDir || '/strm',
      only_matched_strm_dirs: importForm.only_matched_strm_dirs,
      overwrite_existing: importForm.overwrite_existing,
      transfer_mode: importForm.transfer_mode,
      strip_prefix: importForm.strip_prefix.trim() || undefined,
      prepend_prefix: importForm.prepend_prefix.trim() || undefined,
      backup: true,
      auto_queue_missing_nfo: importForm.auto_queue_missing_nfo,
      prune_orphan_strm: importForm.prune_orphan_strm,
    })
    activeJob.value = res.job
    toast.info(res.message || '本地元数据导入任务已启动')
    stopPolling()
    void pollActiveState(false)
  } catch (e: any) {
    toast.error(e?.response?.data?.message || e?.message || '启动导入任务失败')
  } finally {
    submitting.value = false
  }
}

async function handlePauseJob() {
  if (!activeJob.value || activeJob.value.finished || pausing.value) return
  pausing.value = true
  try {
    const res = await pauseStrmPlatformMigrateJob(activeJob.value.job_id)
    activeJob.value = res.job
    toast.info(res.message || '已请求安全暂停')
  } catch (e: any) {
    toast.error(e?.response?.data?.message || e?.message || '暂停失败')
  } finally {
    pausing.value = false
  }
}

async function handleRollbackBackup(item: StrmPlatformMigrateBackupItem) {
  if (!props.canWrite || rollingBackName.value) return
  const ok = await confirm({
    title: '确认从备份一键还原旧 .strm？',
    description: `备份包：${item.backup_filename}\n目标目录：${item.target_dir || rewriteForm.target_dir}\n将还原 ${item.file_count} 个改写前的旧 .strm 文件（不动本地 NFO/海报/字幕）。`,
    confirmText: '确认还原',
    variant: 'destructive',
  })
  if (!ok) return

  rollingBackName.value = item.backup_filename
  try {
    const res = await rollbackStrmPlatformMigrate({
      backup_filename: item.backup_filename,
      target_dir: item.target_dir || rewriteForm.target_dir || undefined,
    })
    toast.success(res.message || `已还原 ${res.restored} 个 .strm`)
    emit('migrated')
  } catch (e: any) {
    toast.error(e?.response?.data?.message || e?.message || '回滚失败')
  } finally {
    rollingBackName.value = null
  }
}

function switchReadonlyTargetToImport() {
  importForm.source_dir = rewriteForm.target_dir
  importForm.target_dir = props.defaultStrmRootDir || '/strm'
  importPreview.value = null
  scenario.value = 'import_metadata'
  toast.info('已切换为「只读导入 NFO/海报/字幕」并自动填入源目录')
}

// --- Centered glass local directory picker modal ---
const dirPicker = reactive({
  open: false,
  targetField: 'rewrite_target' as 'rewrite_target' | 'import_source' | 'import_target',
  loading: false,
  currentPath: '',
  parentPath: '',
  writable: false,
  entries: [] as StrmMigrateDirEntry[],
})

async function loadDirPicker(path?: string) {
  dirPicker.loading = true
  try {
    const res = await browseStrmMigrateDirs(path)
    dirPicker.currentPath = res.current_path || ''
    dirPicker.parentPath = res.parent_path || ''
    dirPicker.writable = Boolean(res.writable)
    dirPicker.entries = res.entries || []
  } catch (e: any) {
    toast.error(e?.response?.data?.message || e?.message || '浏览目录失败')
  } finally {
    dirPicker.loading = false
  }
}

function openDirPicker(field: 'rewrite_target' | 'import_source' | 'import_target') {
  dirPicker.targetField = field
  dirPicker.open = true
  const seed =
    field === 'rewrite_target'
      ? rewriteForm.target_dir
      : field === 'import_source'
        ? importForm.source_dir
        : importForm.target_dir
  void loadDirPicker(seed.trim() || undefined)
}

function confirmPickDir(chosenPath: string) {
  if (!chosenPath) return
  if (dirPicker.targetField === 'rewrite_target') {
    rewriteForm.target_dir = chosenPath
    rewritePreview.value = null
  } else if (dirPicker.targetField === 'import_source') {
    importForm.source_dir = chosenPath
    importPreview.value = null
  } else {
    importForm.target_dir = chosenPath
    importPreview.value = null
  }
  dirPicker.open = false
}

function openNfoBackfillPage() {
  void router.push({ path: '/settings', query: { section: 'media_library', sub: 'scrape' } })
}

const strategyLabel = (key: string): string => {
  switch (key) {
    case 'id_direct':
      return 'ID/PickCode 直连'
    case 'path_aligned':
      return '路径对齐'
    case 'url_path':
      return '旧链接路径'
    case 'parent_stem':
      return '目录+片名唯一'
    case 'ambiguous':
      return '重名歧义跳过'
    case 'unmatched':
      return '未命中跳过'
    default:
      return key
  }
}
</script>

<template>
  <div class="space-y-4 text-xs">
    <!-- 顶部 3 选 1 紧凑场景切换条（单页内切换，不嵌套二级导航栏） -->
    <div class="grid gap-2 sm:grid-cols-3">
      <button
        type="button"
        class="rounded-xl border p-3 text-left transition cursor-pointer"
        :class="
          scenario === 'rewrite_strm'
            ? 'border-[hsl(var(--primary)/0.6)] bg-[hsl(var(--primary)/0.08)] shadow-2xs'
            : 'border-[hsl(var(--border))] bg-[hsl(var(--background)/0.6)] hover:bg-[hsl(var(--muted)/0.35)]'
        "
        @click="scenario = 'rewrite_strm'"
      >
        <div class="flex items-center gap-1.5 font-semibold text-[hsl(var(--foreground))]">
          <FolderSync class="h-3.5 w-3.5 text-[hsl(var(--primary))]" />
          <span>原地改写 .strm（保 NFO）</span>
        </div>
        <p class="mt-1 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
          已停旧平台时使用：原地替换旧 .strm 为本系统 302 链接，保留全部 NFO/海报与 Emby 观看记录
        </p>
      </button>

      <button
        type="button"
        class="rounded-xl border p-3 text-left transition cursor-pointer"
        :class="
          scenario === 'import_metadata'
            ? 'border-[hsl(var(--primary)/0.6)] bg-[hsl(var(--primary)/0.08)] shadow-2xs'
            : 'border-[hsl(var(--border))] bg-[hsl(var(--background)/0.6)] hover:bg-[hsl(var(--muted)/0.35)]'
        "
        @click="scenario = 'import_metadata'"
      >
        <div class="flex items-center gap-1.5 font-semibold text-[hsl(var(--foreground))]">
          <HardDrive class="h-3.5 w-3.5 text-emerald-600 dark:text-emerald-400" />
          <span>只读导入旧目录 NFO/海报</span>
          <span class="rounded-full bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-medium text-emerald-700 dark:text-emerald-300">
            并行过渡
          </span>
        </div>
        <p class="mt-1 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
          旧平台仍在跑（如只读挂在 /media/115）：一键复用现成 NFO/海报/字幕，0 TMDB 消耗且不碰旧库
        </p>
      </button>

      <button
        type="button"
        class="rounded-xl border p-3 text-left transition cursor-pointer"
        :class="
          scenario === 'prefix_only'
            ? 'border-[hsl(var(--primary)/0.6)] bg-[hsl(var(--primary)/0.08)] shadow-2xs'
            : 'border-[hsl(var(--border))] bg-[hsl(var(--background)/0.6)] hover:bg-[hsl(var(--muted)/0.35)]'
        "
        @click="scenario = 'prefix_only'"
      >
        <div class="flex items-center gap-1.5 font-semibold text-[hsl(var(--foreground))]">
          <Globe class="h-3.5 w-3.5 text-sky-600 dark:text-sky-400" />
          <span>仅替换本机 IP / 域名</span>
        </div>
        <p class="mt-1 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
          已是本系统生成的 .strm，仅更换宿主机 IP、端口或反代域名时使用
        </p>
      </button>
    </div>

    <!-- 实时异步预演进度条（模式 1 / 模式 2 共用，支持中途刷新页面自动接续与取消） -->
    <div
      v-if="activePreviewJob && (isPreviewRunning || activePreviewJob.status === 'failed' || activePreviewJob.status === 'cancelled')"
      class="rounded-xl border p-3.5 space-y-2"
      :class="
        activePreviewJob.status === 'failed'
          ? 'border-rose-500/40 bg-rose-500/5'
          : isPreviewRunning
            ? 'border-sky-500/40 bg-sky-500/5'
            : 'border-amber-500/35 bg-amber-500/5'
      "
    >
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex flex-wrap items-center gap-2 font-medium text-[hsl(var(--foreground))]">
          <RefreshCw v-if="isPreviewRunning" class="h-3.5 w-3.5 animate-spin text-sky-500" />
          <AlertTriangle v-else class="h-3.5 w-3.5 text-amber-500" />
          <span>{{ previewStageLabel(activePreviewJob) }}</span>
          <span class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10.5px] tabular-nums">
            {{ activePreviewJob.percent || 0 }}%
          </span>
          <span v-if="activePreviewJob.elapsed_sec !== undefined" class="text-[11px] text-[hsl(var(--muted-foreground))] tabular-nums">
            已耗时 {{ activePreviewJob.elapsed_sec.toFixed(1) }}s
          </span>
          <span
            v-if="previewRestoredFromRefresh && isPreviewRunning"
            class="rounded-full bg-sky-500/15 px-2 py-0.5 text-[10px] text-sky-700 dark:text-sky-300"
          >
            已自动续接后台预演
          </span>
          <span
            v-else-if="isPreviewRunning"
            class="text-[10.5px] text-[hsl(var(--muted-foreground))]"
          >
            （刷新页面后会自动恢复进度）
          </span>
        </div>
        <div class="flex items-center gap-1.5">
          <Button
            v-if="isPreviewRunning"
            size="sm"
            variant="outline"
            class="h-7 px-2.5 text-[11px]"
            :disabled="cancellingPreview || activePreviewJob.cancel_requested"
            @click="handleCancelPreview"
          >
            <X class="mr-1 h-3 w-3" />
            {{ activePreviewJob.cancel_requested ? '正在取消...' : '取消预演' }}
          </Button>
          <button
            v-else
            type="button"
            class="text-[11px] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
            @click="activePreviewJob = null"
          >
            <X class="h-3.5 w-3.5" />
          </button>
        </div>
      </div>

      <div class="h-1.5 w-full overflow-hidden rounded-full bg-[hsl(var(--muted))]">
        <div
          class="h-full rounded-full transition-all duration-300"
          :class="activePreviewJob.status === 'failed' ? 'bg-rose-500' : isPreviewRunning ? 'bg-sky-500' : 'bg-amber-500'"
          :style="{ width: `${Math.min(100, Math.max(4, activePreviewJob.percent || 0))}%` }"
        />
      </div>

      <div class="text-[11px] text-[hsl(var(--muted-foreground))]">
        {{ activePreviewJob.message }}
      </div>
      <div class="flex flex-wrap gap-2 text-[11px] tabular-nums text-[hsl(var(--muted-foreground))]">
        <span>目标已扫 {{ activePreviewJob.scanned_target_dirs }} 目录 / {{ activePreviewJob.scanned_target_strm }} 个 .strm</span>
        <span v-if="activePreviewJob.mode === 'import_metadata'">
          · 源目录已扫 {{ activePreviewJob.scanned_source_dirs }} 目录 / {{ activePreviewJob.scanned_source_files }} 个元数据文件
        </span>
      </div>
    </div>

    <!-- 实时后台迁移进度条（运行中或最近一次完成时展示） -->
    <div
      v-if="activeJob && (isJobRunning || activeJob.status === 'completed' || activeJob.status === 'paused' || activeJob.status === 'failed')"
      class="rounded-xl border p-3.5 space-y-2"
      :class="
        activeJob.status === 'failed'
          ? 'border-rose-500/40 bg-rose-500/5'
          : isJobRunning
            ? 'border-sky-500/40 bg-sky-500/5'
            : activeJob.paused
              ? 'border-amber-500/40 bg-amber-500/5'
              : 'border-emerald-500/35 bg-emerald-500/5'
      "
    >
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center gap-2 font-medium text-[hsl(var(--foreground))]">
          <RefreshCw v-if="isJobRunning" class="h-3.5 w-3.5 animate-spin text-sky-500" />
          <CheckCircle2 v-else-if="activeJob.status === 'completed'" class="h-3.5 w-3.5 text-emerald-500" />
          <AlertTriangle v-else class="h-3.5 w-3.5 text-amber-500" />
          <span>{{ activeJob.mode === 'rewrite_strm' ? '跨平台 STRM 原地改写' : '旧平台本地元数据导入' }}</span>
          <span class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10.5px] tabular-nums">
            {{ activeJob.percent || 0 }}%
          </span>
          <span v-if="activeJob.rate_per_sec" class="text-[11px] text-[hsl(var(--muted-foreground))] tabular-nums">
            {{ activeJob.rate_per_sec }} 项/秒
          </span>
          <span v-if="isJobRunning && formatEta(activeJob.eta_seconds)" class="text-[11px] text-sky-600 dark:text-sky-400">
            剩余 {{ formatEta(activeJob.eta_seconds) }}
          </span>
        </div>
        <div class="flex items-center gap-1.5">
          <Button
            v-if="isJobRunning && canWrite"
            size="sm"
            variant="outline"
            class="h-7 px-2.5 text-[11px]"
            :disabled="pausing || activeJob.cancel_requested"
            @click="handlePauseJob"
          >
            <Pause class="mr-1 h-3 w-3" />
            {{ activeJob.cancel_requested ? '正在暂停...' : '安全暂停' }}
          </Button>
          <button
            v-if="activeJob.finished"
            type="button"
            class="text-[11px] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
            @click="activeJob = null"
          >
            <X class="h-3.5 w-3.5" />
          </button>
        </div>
      </div>

      <div class="h-1.5 w-full overflow-hidden rounded-full bg-[hsl(var(--muted))]">
        <div
          class="h-full rounded-full transition-all duration-300"
          :class="activeJob.status === 'failed' ? 'bg-rose-500' : isJobRunning ? 'bg-sky-500' : 'bg-emerald-500'"
          :style="{ width: `${Math.min(100, Math.max(2, activeJob.percent || 0))}%` }"
        />
      </div>

      <div class="text-[11px] text-[hsl(var(--muted-foreground))]">
        {{ activeJob.message }}
      </div>
      <div class="flex flex-wrap gap-2 text-[11px] tabular-nums text-[hsl(var(--muted-foreground))]">
        <template v-if="activeJob.mode === 'rewrite_strm'">
          <span>已改写 {{ activeJob.rewritten }}</span>
          <span>· 已就绪 {{ activeJob.already_migrated }}</span>
          <span>· 歧义跳过 {{ activeJob.ambiguous }}</span>
          <span>· 未匹配 {{ activeJob.unmatched }}</span>
          <span v-if="activeJob.backup_filename" class="font-mono text-emerald-600 dark:text-emerald-400">
            · 备份：{{ activeJob.backup_filename }}
          </span>
        </template>
        <template v-else>
          <span>硬链 {{ activeJob.hardlinked }}</span>
          <span>· 复制 {{ activeJob.copied }}</span>
          <template v-if="activeJob.skipped_existing !== undefined || activeJob.skipped_unmatched_dir !== undefined">
            <span>· 已存在跳过 {{ activeJob.skipped_existing ?? 0 }}</span>
            <span>· 无对应目录跳过 {{ activeJob.skipped_unmatched_dir ?? 0 }}</span>
          </template>
          <span v-else>· 跳过 {{ activeJob.skipped }}</span>
          <span
            v-if="(activeJob.show_parent_matched_count || 0) > 0 || (activeJob.companion_subdir_matched_count || 0) > 0"
            class="text-emerald-600 dark:text-emerald-400"
          >
            · 含剧集父目录 {{ activeJob.show_parent_matched_count || 0 }} / 附属子目录 {{ activeJob.companion_subdir_matched_count || 0 }}
          </span>
          <span v-if="activeJob.bytes_transferred">· 已传 {{ formatBytes(activeJob.bytes_transferred) }}</span>
        </template>
        <span v-if="activeJob.pruned_orphans" class="text-amber-700 dark:text-amber-300">
          · 已清理孤儿 {{ activeJob.pruned_orphans }} 个 .strm（{{ activeJob.pruned_dirs || 0 }} 目录）
        </span>
        <span v-if="activeJob.tmdb_backfill_queued" class="text-sky-600 dark:text-sky-400">
          · 已排队 TMDB 补全 {{ activeJob.missing_nfo_dirs || 0 }} 个缺 NFO 目录
        </span>
      </div>
      <div
        v-if="activeJob.finished && activeJob.mode === 'import_metadata' && activeJob.unmatched_top_prefixes?.length"
        class="flex flex-wrap items-center gap-1.5 rounded-lg bg-amber-500/5 border border-amber-500/25 px-2.5 py-1.5 text-[11px] text-amber-800 dark:text-amber-300"
      >
        <span>无对应 STRM 跳过 Top 前缀：</span>
        <span
          v-for="item in activeJob.unmatched_top_prefixes.slice(0, 5)"
          :key="item.prefix"
          class="rounded bg-[hsl(var(--background)/0.8)] px-1.5 py-0.5 font-mono text-[10.5px]"
        >
          {{ item.prefix }} ({{ item.count }})
        </span>
      </div>
      <div v-if="activeJob.finished && (activeJob.tmdb_backfill_queued || (activeJob.missing_nfo_dirs || 0) > 0)" class="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-[hsl(var(--background)/0.7)] px-2.5 py-1.5 text-[11px]">
        <span class="text-[hsl(var(--muted-foreground))]">
          {{ activeJob.tmdb_backfill_queued ? `TMDB 后台补全队列已启动（${activeJob.missing_nfo_dirs || 0} 个缺失 NFO 作品目录）` : activeJob.tmdb_backfill_message }}
        </span>
        <Button type="button" size="sm" variant="outline" class="h-6 px-2 text-[11px]" @click="openNfoBackfillPage">
          查看 NFO 补全进度
          <ArrowRight class="ml-1 h-3 w-3" />
        </Button>
      </div>
    </div>

    <!-- ================= 模式 1：原地改写 .strm（保 NFO/海报） ================= -->
    <div v-if="scenario === 'rewrite_strm'" class="space-y-3">
      <div class="rounded-xl border border-emerald-500/25 bg-emerald-500/5 px-3 py-2 text-[11px] text-emerald-800 dark:text-emerald-300 flex items-start gap-2">
        <ShieldCheck class="h-4 w-4 shrink-0 mt-0.5" />
        <span>
          <strong>零删除承诺：</strong>仅按本地网盘目录缓存（0 网盘 API）原地改写匹配成功的 <code>.strm</code> 首行，绝不删除任何 <code>.nfo</code>、海报、字幕或未匹配文件；改写前默认打包旧 <code>.strm</code> 备份并支持一键回滚。
        </span>
      </div>

      <div class="grid gap-3 sm:grid-cols-2">
        <label class="block">
          <span class="mb-1 block font-medium text-[hsl(var(--foreground))]">存量 STRM 目录（容器内路径，需可写）</span>
          <div class="flex gap-1.5">
            <Input v-model="rewriteForm.target_dir" placeholder="/strm" :disabled="!canWrite || isJobRunning" />
            <Button type="button" size="sm" variant="outline" class="shrink-0" :disabled="isJobRunning" @click="openDirPicker('rewrite_target')">
              <FolderOpen class="mr-1 h-3.5 w-3.5" />
              选择
            </Button>
          </div>
        </label>

        <label class="block">
          <span class="mb-1 block font-medium text-[hsl(var(--foreground))]">限定匹配网盘账号（可选）</span>
          <select
            v-model="rewriteForm.account_id"
            class="h-9 w-full rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 text-xs text-[hsl(var(--foreground))]"
            :disabled="!canWrite || isJobRunning"
          >
            <option value="">全部已启用网盘账号（自动匹配）</option>
            <option v-for="acc in accounts" :key="acc.id" :value="String(acc.id)">
              {{ acc.name }}（{{ acc.drive_type }}）
            </option>
          </select>
        </label>
      </div>

      <div class="space-y-2">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <label class="inline-flex items-center gap-2 cursor-pointer">
            <input v-model="rewriteForm.backup" type="checkbox" class="rounded" :disabled="!canWrite || isJobRunning" />
            改写前自动 ZIP 备份旧 .strm（支持一键回滚）
          </label>
          <button
            type="button"
            class="inline-flex items-center gap-1 text-[11px] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
            @click="rewriteAdvancedOpen = !rewriteAdvancedOpen"
          >
            <ChevronDown v-if="rewriteAdvancedOpen" class="h-3 w-3" />
            <ChevronRight v-else class="h-3 w-3" />
            手动路径对齐微调（一般留空自动识别）
          </button>
        </div>
        <div class="flex flex-wrap items-center gap-x-5 gap-y-1.5 text-[11.5px]">
          <label class="inline-flex items-center gap-2 cursor-pointer">
            <input v-model="rewriteForm.auto_queue_missing_nfo" type="checkbox" class="rounded" :disabled="!canWrite || isJobRunning" />
            <span class="text-[hsl(var(--foreground))]">迁移后自动排队 TMDB 后台补全缺失 NFO（跳过已有）</span>
          </label>
          <label class="inline-flex items-center gap-2 cursor-pointer text-amber-700 dark:text-amber-300">
            <input v-model="rewriteForm.prune_orphan_strm" type="checkbox" class="rounded" :disabled="!canWrite || isJobRunning" />
            <span>同步清理网盘已不存在的孤儿 .strm 与空作品文件夹（删前 ZIP 备份）</span>
          </label>
        </div>
      </div>

      <div v-if="rewriteAdvancedOpen" class="grid gap-3 rounded-xl bg-[hsl(var(--muted)/0.35)] p-3 sm:grid-cols-2">
        <label class="block">
          <span class="mb-1 block text-[11px] text-[hsl(var(--muted-foreground))]">剥离磁盘前缀（如 <code>115/</code> 或 <code>Emby/</code>）</span>
          <Input v-model="rewriteForm.strip_prefix" placeholder="留空自动探测" :disabled="isJobRunning" />
        </label>
        <label class="block">
          <span class="mb-1 block text-[11px] text-[hsl(var(--muted-foreground))]">补齐网盘前缀（如 <code>Emby/</code>）</span>
          <Input v-model="rewriteForm.prepend_prefix" placeholder="留空自动探测" :disabled="isJobRunning" />
        </label>
      </div>

      <!-- 模式 1 预演结果看板 -->
      <div v-if="rewritePreview" class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.28)] p-3 space-y-2.5">
        <div
          v-if="rewritePreview.warning"
          class="rounded-lg border border-amber-500/40 bg-amber-500/10 p-2.5 text-[11px] text-amber-800 dark:text-amber-300 space-y-2"
        >
          <div>{{ rewritePreview.warning }}</div>
          <Button
            v-if="!rewritePreview.writable"
            type="button"
            size="sm"
            variant="outline"
            class="h-7 px-2.5 text-[11px]"
            @click="switchReadonlyTargetToImport"
          >
            <ArrowRight class="mr-1 h-3 w-3" />
            改用「只读导入旧目录 NFO/海报」模式
          </Button>
        </div>

        <div class="font-medium text-[hsl(var(--foreground))]">{{ rewritePreview.message }}</div>

        <div class="flex flex-wrap gap-1.5 text-[11px]">
          <span class="rounded-full bg-[hsl(var(--background))] border border-[hsl(var(--border))] px-2 py-0.5 tabular-nums">
            命中率 <strong>{{ rewritePreview.hit_rate_percent }}%</strong>
          </span>
          <span class="rounded-full bg-sky-500/15 px-2 py-0.5 text-sky-700 dark:text-sky-300 tabular-nums">
            待改写 {{ rewritePreview.counts.will_rewrite || 0 }}
          </span>
          <span class="rounded-full bg-emerald-500/15 px-2 py-0.5 text-emerald-700 dark:text-emerald-300 tabular-nums">
            已就绪 {{ rewritePreview.counts.already_migrated || 0 }}
          </span>
          <span v-if="rewritePreview.counts.id_direct" class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 tabular-nums">
            ID/PickCode 直连 {{ rewritePreview.counts.id_direct }}
          </span>
          <span v-if="rewritePreview.counts.path_aligned" class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 tabular-nums">
            路径对齐 {{ rewritePreview.counts.path_aligned }}
          </span>
          <span v-if="rewritePreview.counts.parent_stem" class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 tabular-nums">
            目录+片名 {{ rewritePreview.counts.parent_stem }}
          </span>
          <span
            v-if="rewritePreview.counts.ambiguous || rewritePreview.counts.unmatched"
            class="rounded-full bg-amber-500/15 px-2 py-0.5 text-amber-700 dark:text-amber-300 tabular-nums"
          >
            跳过（歧义 {{ rewritePreview.counts.ambiguous || 0 }} / 未匹配 {{ rewritePreview.counts.unmatched || 0 }}）
          </span>
          <span
            v-if="rewritePreview.counts.missing_nfo_dirs && rewritePreview.tmdb_backfill_eligible !== false"
            class="rounded-full bg-indigo-500/15 px-2 py-0.5 text-indigo-700 dark:text-indigo-300 tabular-nums"
          >
            {{
              rewritePreview.tmdb_backfill_dir_prefix
                ? `仅补全 ${rewritePreview.tmdb_backfill_dir_prefix} 下 ${rewritePreview.counts.missing_nfo_dirs} 个缺 NFO 目录`
                : `缺 NFO 待补全 ${rewritePreview.counts.missing_nfo_dirs} 目录`
            }}
          </span>
          <span
            v-else-if="rewritePreview.counts.missing_nfo_dirs && rewritePreview.tmdb_backfill_eligible === false"
            class="rounded-full bg-amber-500/15 px-2 py-0.5 text-amber-700 dark:text-amber-300 tabular-nums"
          >
            缺 NFO {{ rewritePreview.counts.missing_nfo_dirs }} 目录（不在 /strm 根目录内，不自动排队 TMDB）
          </span>
          <span
            v-if="rewritePreview.counts.orphan_strm_count"
            class="rounded-full bg-rose-500/15 px-2 py-0.5 text-rose-700 dark:text-rose-300 tabular-nums"
          >
            待清理孤儿 {{ rewritePreview.counts.orphan_strm_count }} 个 .strm / {{ rewritePreview.counts.orphan_empty_dirs_count || 0 }} 空目录
          </span>
        </div>

        <div v-if="rewritePreview.detected_sources?.length" class="flex flex-wrap items-center gap-1.5 text-[11px] text-[hsl(var(--muted-foreground))]">
          <span>识别到的旧链接来源：</span>
          <span
            v-for="src in rewritePreview.detected_sources"
            :key="src.key"
            class="rounded-md bg-[hsl(var(--background)/0.75)] px-1.5 py-0.5 font-mono text-[10.5px]"
          >
            {{ src.label }} ({{ src.count }})
          </span>
        </div>

        <div v-if="rewritePreview.samples?.length" class="space-y-1.5 max-h-52 overflow-auto">
          <div class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">改写对照样本（前 {{ rewritePreview.samples.length }} 条）：</div>
          <div
            v-for="sp in rewritePreview.samples"
            :key="sp.path"
            class="rounded-lg bg-[hsl(var(--background)/0.7)] p-2 font-mono text-[10.5px] space-y-0.5"
          >
            <div class="flex items-center justify-between gap-2 text-[hsl(var(--muted-foreground))]">
              <span class="truncate">{{ sp.path }}</span>
              <span class="shrink-0 rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10px]">
                {{ strategyLabel(sp.strategy) }} · {{ sp.account }}
              </span>
            </div>
            <div class="truncate text-rose-500 dark:text-rose-400">- {{ sp.before }}</div>
            <div class="truncate text-emerald-600 dark:text-emerald-400">+ {{ sp.after }}</div>
          </div>
        </div>

        <div v-if="rewritePreview.unmatched_samples?.length" class="space-y-1 max-h-36 overflow-auto">
          <div class="text-[11px] font-medium text-amber-700 dark:text-amber-300">未匹配 / 歧义跳过样本（均保持原样不修改）：</div>
          <div
            v-for="um in rewritePreview.unmatched_samples"
            :key="um.path"
            class="flex items-center justify-between gap-2 rounded bg-amber-500/5 px-2 py-1 font-mono text-[10.5px]"
          >
            <span class="truncate">{{ um.path }}</span>
            <span class="shrink-0 text-amber-700 dark:text-amber-300">{{ strategyLabel(um.reason) }}</span>
          </div>
        </div>
      </div>

      <div class="flex flex-wrap items-center gap-2 border-t border-[hsl(var(--border)/0.6)] pt-3">
        <Button type="button" size="sm" variant="outline" :disabled="rewritePreviewing || isJobRunning" @click="handlePreviewRewrite">
          <Search class="mr-1 h-3.5 w-3.5" :class="{ 'animate-pulse': rewritePreviewing }" />
          {{ rewritePreviewing ? '正在预演分析...' : '步骤 1 · 预演匹配（不写盘）' }}
        </Button>
        <Button
          type="button"
          size="sm"
          :disabled="!canWrite || submitting || isJobRunning || (rewritePreview !== null && !rewritePreview.writable)"
          @click="handleStartRewrite"
        >
          <Play class="mr-1 h-3.5 w-3.5" />
          {{ submitting ? '提交中...' : '步骤 2 · 开始原地改写 .strm' }}
        </Button>
      </div>

      <!-- 最近 ZIP 备份与一键回滚 -->
      <div v-if="backups.length" class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] p-3 space-y-1.5">
        <div class="flex items-center gap-1.5 font-medium text-[hsl(var(--foreground))]">
          <History class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
          <span>最近原地改写备份（支持一键还原旧 .strm）</span>
        </div>
        <div
          v-for="bk in backups"
          :key="bk.backup_filename"
          class="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-[hsl(var(--background)/0.7)] px-2.5 py-1.5 text-[11px]"
        >
          <div class="min-w-0">
            <div class="truncate font-mono text-[hsl(var(--foreground))]">{{ bk.backup_filename }}</div>
            <div class="text-[10.5px] text-[hsl(var(--muted-foreground))]">
              {{ bk.file_count }} 个 .strm · {{ formatBytes(bk.size_bytes) }} · {{ bk.target_dir || '-' }}
            </div>
          </div>
          <Button
            v-if="canWrite"
            type="button"
            size="sm"
            variant="outline"
            class="h-7 px-2 text-[11px]"
            :disabled="rollingBackName === bk.backup_filename || isJobRunning"
            @click="handleRollbackBackup(bk)"
          >
            <RotateCcw class="mr-1 h-3 w-3" />
            {{ rollingBackName === bk.backup_filename ? '还原中...' : '一键回滚' }}
          </Button>
        </div>
      </div>
    </div>

    <!-- ================= 模式 2：从旧目录只读导入 NFO/海报/字幕 ================= -->
    <div v-else-if="scenario === 'import_metadata'" class="space-y-3">
      <div class="rounded-xl border border-sky-500/25 bg-sky-500/5 px-3 py-2 text-[11px] text-sky-800 dark:text-sky-300 flex items-start gap-2">
        <ShieldCheck class="h-4 w-4 shrink-0 mt-0.5" />
        <span>
          <strong>双平台并行过渡推荐：</strong>源目录严格只读（如已挂在 <code>/media/115</code> 的 CloudMediaSync 目录），仅迁移 <code>.nfo</code>、海报/剧照、外挂字幕和 <code>-mediainfo.json</code>，绝不覆盖新 <code>.strm</code>；同盘优先零空间硬链接，跨盘自动差量复制。
        </span>
      </div>

      <div class="grid gap-3 sm:grid-cols-2">
        <label class="block">
          <span class="mb-1 block font-medium text-[hsl(var(--foreground))]">旧平台源目录（只读即可，如 /media/115）</span>
          <div class="flex gap-1.5">
            <Input v-model="importForm.source_dir" placeholder="/media/115" :disabled="isJobRunning" />
            <Button type="button" size="sm" variant="outline" class="shrink-0" :disabled="isJobRunning" @click="openDirPicker('import_source')">
              <FolderOpen class="mr-1 h-3.5 w-3.5" />
              选择
            </Button>
          </div>
        </label>

        <label class="block">
          <span class="mb-1 block font-medium text-[hsl(var(--foreground))]">目标 STRM 目录（默认当前 /strm）</span>
          <div class="flex gap-1.5">
            <Input v-model="importForm.target_dir" placeholder="/strm" :disabled="isJobRunning" />
            <Button type="button" size="sm" variant="outline" class="shrink-0" :disabled="isJobRunning" @click="openDirPicker('import_target')">
              <FolderOpen class="mr-1 h-3.5 w-3.5" />
              选择
            </Button>
          </div>
        </label>
      </div>

      <div class="space-y-2">
        <div class="flex flex-wrap items-center gap-x-4 gap-y-2">
          <label class="inline-flex items-center gap-2 cursor-pointer">
            <input v-model="importForm.only_matched_strm_dirs" type="checkbox" class="rounded" :disabled="isJobRunning" />
            仅导入目标已有 .strm 的作品目录（不搬废片）
          </label>
          <label class="inline-flex items-center gap-2 cursor-pointer">
            <input v-model="importForm.overwrite_existing" type="checkbox" class="rounded" :disabled="isJobRunning" />
            覆盖目标已存在同名文件（默认跳过）
          </label>
          <label class="inline-flex items-center gap-1.5">
            <span class="text-[hsl(var(--muted-foreground))]">方式：</span>
            <select
              v-model="importForm.transfer_mode"
              class="h-7 rounded border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2 text-[11px]"
              :disabled="isJobRunning"
            >
              <option value="auto">自动（同盘硬链 / 跨盘复制）</option>
              <option value="copy">始终复制（完全独立）</option>
            </select>
          </label>
          <button
            type="button"
            class="ml-auto inline-flex items-center gap-1 text-[11px] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
            @click="importAdvancedOpen = !importAdvancedOpen"
          >
            <ChevronDown v-if="importAdvancedOpen" class="h-3 w-3" />
            <ChevronRight v-else class="h-3 w-3" />
            目录对齐微调
          </button>
        </div>
        <div class="flex flex-wrap items-center gap-x-5 gap-y-1.5 text-[11.5px]">
          <label class="inline-flex items-center gap-2 cursor-pointer">
            <input v-model="importForm.auto_queue_missing_nfo" type="checkbox" class="rounded" :disabled="isJobRunning" />
            <span class="text-[hsl(var(--foreground))]">导入后自动排队 TMDB 后台补全缺失 NFO（仅补缺失，绝不覆盖）</span>
          </label>
          <label class="inline-flex items-center gap-2 cursor-pointer text-amber-700 dark:text-amber-300">
            <input v-model="importForm.prune_orphan_strm" type="checkbox" class="rounded" :disabled="isJobRunning" />
            <span>同步清理目标目录网盘已失联孤儿 .strm 与空文件夹（源目录不动，删前 ZIP 备份）</span>
          </label>
        </div>
      </div>

      <div v-if="importAdvancedOpen" class="grid gap-3 rounded-xl bg-[hsl(var(--muted)/0.35)] p-3 sm:grid-cols-2">
        <label class="block">
          <span class="mb-1 block text-[11px] text-[hsl(var(--muted-foreground))]">剥离源目录前缀（如 <code>Emby/</code>）</span>
          <Input v-model="importForm.strip_prefix" placeholder="留空自动对齐" :disabled="isJobRunning" />
        </label>
        <label class="block">
          <span class="mb-1 block text-[11px] text-[hsl(var(--muted-foreground))]">补齐目标子目录前缀（如 <code>115/</code>）</span>
          <Input v-model="importForm.prepend_prefix" placeholder="留空自动对齐" :disabled="isJobRunning" />
        </label>
      </div>

      <!-- 模式 2 预演结果看板 -->
      <div v-if="importPreview" class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.28)] p-3 space-y-2.5">
        <div
          v-if="importPreview.warning"
          class="rounded-lg border border-amber-500/40 bg-amber-500/10 p-2.5 text-[11px] text-amber-800 dark:text-amber-300"
        >
          {{ importPreview.warning }}
        </div>

        <div class="font-medium text-[hsl(var(--foreground))]">{{ importPreview.message }}</div>

        <div class="flex flex-wrap gap-1.5 text-[11px]">
          <span class="rounded-full bg-emerald-500/15 px-2 py-0.5 text-emerald-700 dark:text-emerald-300 tabular-nums">
            待导入 {{ importPreview.counts.will_import || 0 }}（{{ formatBytes(importPreview.counts.total_bytes || 0) }}）
          </span>
          <span class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 tabular-nums">
            NFO {{ importPreview.counts.nfo_count || 0 }}
          </span>
          <span class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 tabular-nums">
            图片 {{ importPreview.counts.image_count || 0 }}
          </span>
          <span class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 tabular-nums">
            字幕 {{ importPreview.counts.subtitle_count || 0 }}
          </span>
          <span
            v-if="(importPreview.counts.show_parent_matched_count || 0) > 0 || (importPreview.counts.companion_subdir_matched_count || 0) > 0"
            class="rounded-full bg-emerald-500/10 border border-emerald-500/25 px-2 py-0.5 text-emerald-700 dark:text-emerald-300 tabular-nums"
          >
            含剧集父目录 {{ importPreview.counts.show_parent_matched_count || 0 }} / 附属子目录 {{ importPreview.counts.companion_subdir_matched_count || 0 }}
          </span>
          <span
            v-if="importPreview.counts.skipped_existing"
            class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[hsl(var(--muted-foreground))] tabular-nums"
          >
            已存在跳过 {{ importPreview.counts.skipped_existing }}
          </span>
          <span
            v-if="importPreview.counts.skipped_unmatched_dir"
            class="rounded-full bg-amber-500/15 px-2 py-0.5 text-amber-700 dark:text-amber-300 tabular-nums"
          >
            无对应 STRM 目录跳过 {{ importPreview.counts.skipped_unmatched_dir }}
          </span>
          <span class="rounded-full bg-[hsl(var(--background))] border border-[hsl(var(--border))] px-2 py-0.5">
            {{ importPreview.effective_action === 'hardlink' ? '同卷硬链接（0 额外空间）' : '跨卷差量复制' }}
          </span>
          <span
            v-if="importPreview.alignment.strip_prefix || importPreview.alignment.prepend_prefix"
            class="rounded-full bg-sky-500/15 px-2 py-0.5 text-sky-700 dark:text-sky-300 font-mono text-[10.5px]"
          >
            自动对齐：-{{ importPreview.alignment.strip_prefix || '无' }} / +{{ importPreview.alignment.prepend_prefix || '无' }}
          </span>
          <span
            v-if="importPreview.counts.missing_nfo_dirs && importPreview.tmdb_backfill_eligible !== false"
            class="rounded-full bg-indigo-500/15 px-2 py-0.5 text-indigo-700 dark:text-indigo-300 tabular-nums"
          >
            {{
              importPreview.tmdb_backfill_dir_prefix
                ? `仅补全 ${importPreview.tmdb_backfill_dir_prefix} 下 ${importPreview.counts.missing_nfo_dirs} 个缺 NFO 目录`
                : `导入后缺 NFO 待补全 ${importPreview.counts.missing_nfo_dirs} 目录`
            }}
          </span>
          <span
            v-else-if="importPreview.counts.missing_nfo_dirs && importPreview.tmdb_backfill_eligible === false"
            class="rounded-full bg-amber-500/15 px-2 py-0.5 text-amber-700 dark:text-amber-300 tabular-nums"
          >
            导入后缺 NFO {{ importPreview.counts.missing_nfo_dirs }} 目录（不在 /strm 根目录内，不自动排队 TMDB）
          </span>
          <span
            v-if="importPreview.counts.orphan_strm_count"
            class="rounded-full bg-rose-500/15 px-2 py-0.5 text-rose-700 dark:text-rose-300 tabular-nums"
          >
            待清理孤儿 {{ importPreview.counts.orphan_strm_count }} 个 .strm / {{ importPreview.counts.orphan_empty_dirs_count || 0 }} 空目录
          </span>
        </div>

        <!-- 可折叠：未命中源目录分布（Top 前缀可一键填入剥离前缀重测 + 样本目录） -->
        <div
          v-if="(importPreview.counts.skipped_unmatched_dir || 0) > 0 && ((importPreview.unmatched_top_prefixes?.length || 0) > 0 || (importPreview.unmatched_dir_samples?.length || 0) > 0)"
          class="rounded-lg border border-amber-500/30 bg-amber-500/5 p-2.5 space-y-2"
        >
          <button
            type="button"
            class="flex w-full items-center justify-between gap-2 text-left text-[11px] font-medium text-amber-800 dark:text-amber-300 cursor-pointer"
            @click="unmatchedPanelOpen = !unmatchedPanelOpen"
          >
            <span class="inline-flex items-center gap-1">
              <ChevronDown v-if="unmatchedPanelOpen" class="h-3.5 w-3.5" />
              <ChevronRight v-else class="h-3.5 w-3.5" />
              未命中源目录分布（无对应 STRM 跳过 {{ importPreview.counts.skipped_unmatched_dir }} 个文件，点此排查是否废片或需剥离前缀）
            </span>
            <span class="text-[10.5px] opacity-80">{{ unmatchedPanelOpen ? '收起' : '展开详情' }}</span>
          </button>

          <div v-if="unmatchedPanelOpen" class="space-y-2 pt-1 border-t border-amber-500/20">
            <div v-if="importPreview.unmatched_top_prefixes?.length" class="space-y-1">
              <div class="text-[10.5px] text-[hsl(var(--muted-foreground))]">
                按源目录前缀汇总 Top {{ importPreview.unmatched_top_prefixes.length }}（点击前缀可一键填入「剥离源目录前缀」并重新预演）：
              </div>
              <div class="flex flex-wrap gap-1.5">
                <button
                  v-for="item in importPreview.unmatched_top_prefixes"
                  :key="item.prefix"
                  type="button"
                  :disabled="item.prefix === '(根目录)' || importPreviewing || isJobRunning"
                  class="rounded-md border border-amber-500/35 bg-[hsl(var(--background)/0.85)] px-2 py-0.5 font-mono text-[10.5px] text-amber-800 dark:text-amber-200 transition hover:bg-amber-500/15 disabled:opacity-60 cursor-pointer disabled:cursor-default"
                  :title="item.sample_dir ? `示例目录：${item.sample_dir}` : item.prefix"
                  @click="applyUnmatchedStripPrefix(item.prefix)"
                >
                  {{ item.prefix }} <span class="tabular-nums opacity-80">({{ item.count }})</span>
                </button>
              </div>
            </div>

            <div v-if="importPreview.unmatched_dir_samples?.length" class="space-y-1 max-h-40 overflow-auto">
              <div class="text-[10.5px] text-[hsl(var(--muted-foreground))]">
                具体未命中源目录样本（前 {{ importPreview.unmatched_dir_samples.length }} 条）：
              </div>
              <div
                v-for="um in importPreview.unmatched_dir_samples"
                :key="`${um.source_dir}-${um.sample_file}`"
                class="rounded bg-[hsl(var(--background)/0.75)] px-2 py-1 font-mono text-[10.5px] space-y-0.5"
              >
                <div class="truncate text-[hsl(var(--foreground))]">源目录：{{ um.source_dir }} <span class="text-[hsl(var(--muted-foreground))]">（例：{{ um.sample_file }}）</span></div>
                <div class="truncate text-amber-700 dark:text-amber-300">映射目标：{{ um.mapped_dir }}（目标无匹配 .strm）</div>
              </div>
            </div>
          </div>
        </div>

        <div v-if="importPreview.samples?.length" class="space-y-1 max-h-44 overflow-auto">
          <div class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">目录映射样本（前 {{ importPreview.samples.length }} 条）：</div>
          <div
            v-for="sp in importPreview.samples"
            :key="sp.source_rel"
            class="rounded bg-[hsl(var(--background)/0.7)] px-2 py-1 font-mono text-[10.5px] space-y-0.5"
          >
            <div class="truncate text-[hsl(var(--muted-foreground))]">源：{{ sp.source_rel }}</div>
            <div class="truncate text-emerald-600 dark:text-emerald-400">
              → {{ sp.target_rel }}（{{ formatBytes(sp.size_bytes || 0) }}）
            </div>
          </div>
        </div>
      </div>

      <div class="flex flex-wrap items-center gap-2 border-t border-[hsl(var(--border)/0.6)] pt-3">
        <Button type="button" size="sm" variant="outline" :disabled="importPreviewing || isJobRunning" @click="handlePreviewImport">
          <Search class="mr-1 h-3.5 w-3.5" :class="{ 'animate-pulse': importPreviewing }" />
          {{ importPreviewing ? '正在统计目录...' : '步骤 1 · 预演目录对齐与体积' }}
        </Button>
        <Button
          type="button"
          size="sm"
          :disabled="!canWrite || submitting || isJobRunning || (importPreview !== null && !importPreview.writable)"
          @click="handleStartImport"
        >
          <Play class="mr-1 h-3.5 w-3.5" />
          {{ submitting ? '提交中...' : '步骤 2 · 开始一键导入 NFO/海报' }}
        </Button>
      </div>
    </div>

    <!-- ================= 模式 3：原「仅替换本机 IP/域名」插槽 ================= -->
    <div v-else>
      <slot name="prefix-rewrite" />
    </div>

    <!-- 居中毛玻璃本地目录选择器弹窗 -->
    <Teleport to="body">
      <div
        v-if="dirPicker.open"
        class="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4 backdrop-blur-xs"
        @click.self="dirPicker.open = false"
      >
        <div class="modal-surface flex max-h-[82dvh] w-full max-w-xl flex-col overflow-hidden rounded-[24px] sm:rounded-[28px] border border-[hsl(var(--border))] shadow-2xl">
          <div class="flex items-center justify-between gap-2 border-b border-[hsl(var(--border)/0.7)] px-5 py-3.5">
            <div>
              <h4 class="text-sm font-semibold text-[hsl(var(--foreground))]">
                {{ dirPicker.targetField === 'import_source' ? '选择旧平台源目录（只读安全）' : '选择目标 STRM 目录' }}
              </h4>
              <p class="mt-0.5 text-[11px] font-mono text-[hsl(var(--muted-foreground))]">
                {{ dirPicker.currentPath || '允许访问的挂载根目录（/strm、/media、/downloads）' }}
              </p>
            </div>
            <button
              type="button"
              class="rounded-full p-1.5 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--muted))] cursor-pointer"
              @click="dirPicker.open = false"
            >
              <X class="h-4 w-4" />
            </button>
          </div>

          <div class="flex items-center justify-between gap-2 border-b border-[hsl(var(--border)/0.5)] bg-[hsl(var(--muted)/0.3)] px-5 py-2 text-xs">
            <div class="flex items-center gap-1.5">
              <Button
                v-if="dirPicker.currentPath"
                type="button"
                size="sm"
                variant="ghost"
                class="h-7 px-2 text-xs"
                @click="loadDirPicker(dirPicker.parentPath || undefined)"
              >
                <ArrowLeft class="mr-1 h-3 w-3" />
                {{ dirPicker.parentPath ? '上一级' : '返回根目录' }}
              </Button>
              <span
                v-if="dirPicker.currentPath"
                class="rounded-full px-2 py-0.5 text-[10.5px]"
                :class="dirPicker.writable ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300' : 'bg-amber-500/15 text-amber-700 dark:text-amber-300'"
              >
                {{ dirPicker.writable ? '可读写' : '只读挂载' }}
              </span>
            </div>
            <Button
              v-if="dirPicker.currentPath"
              type="button"
              size="sm"
              class="h-7 px-3 text-xs"
              @click="confirmPickDir(dirPicker.currentPath)"
            >
              选择当前目录
            </Button>
          </div>

          <div class="flex-1 overflow-y-auto p-3 space-y-1">
            <div v-if="dirPicker.loading" class="py-10 text-center text-xs text-[hsl(var(--muted-foreground))]">
              正在读取目录...
            </div>
            <div v-else-if="!dirPicker.entries.length" class="py-10 text-center text-xs text-[hsl(var(--muted-foreground))]">
              当前目录下没有更深层子目录，可直接点击上方「选择当前目录」。
            </div>
            <div
              v-for="ent in dirPicker.entries"
              :key="ent.path"
              class="flex items-center justify-between gap-2 rounded-xl border border-transparent px-3 py-2 text-xs hover:border-[hsl(var(--border))] hover:bg-[hsl(var(--muted)/0.45)]"
            >
              <button
                type="button"
                class="flex min-w-0 flex-1 items-center gap-2 text-left cursor-pointer"
                @click="loadDirPicker(ent.path)"
              >
                <FolderOpen class="h-4 w-4 shrink-0 text-amber-500" />
                <div class="min-w-0">
                  <div class="truncate font-medium text-[hsl(var(--foreground))]">{{ ent.name }}</div>
                  <div class="truncate font-mono text-[10.5px] text-[hsl(var(--muted-foreground))]">{{ ent.path }}</div>
                </div>
              </button>
              <div class="flex shrink-0 items-center gap-1">
                <span v-if="ent.has_strm_hint" class="rounded bg-sky-500/15 px-1.5 py-0.5 text-[10px] text-sky-700 dark:text-sky-300">STRM</span>
                <span v-if="ent.has_nfo_hint" class="rounded bg-emerald-500/15 px-1.5 py-0.5 text-[10px] text-emerald-700 dark:text-emerald-300">NFO</span>
                <span v-if="!ent.writable" class="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] text-amber-700 dark:text-amber-300">只读</span>
                <Button type="button" size="sm" variant="ghost" class="h-7 px-2 text-[11px]" @click="confirmPickDir(ent.path)">
                  选用
                </Button>
              </div>
            </div>
          </div>
        </div>
      </div>
    </Teleport>
  </div>
</template>
