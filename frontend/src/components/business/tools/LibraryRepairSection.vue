<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import {
  AlertTriangle,
  CheckCircle2,
  CheckSquare,
  ChevronDown,
  ChevronRight,
  FolderSync,
  ListOrdered,
  Loader2,
  Play,
  RefreshCw,
  RotateCcw,
  Square,
  Wrench,
  X,
} from 'lucide-vue-next'
import VarietyRenumberPanel from './VarietyRenumberPanel.vue'
import {
  applyLibraryRepair,
  cancelLibraryRepairJob,
  fetchLibraryRepairJob,
  fetchLibraryRepairRunDetail,
  fetchLibraryRepairRuns,
  fetchLibraryRepairState,
  previewLibraryRepair,
  rollbackLibraryRepairRun,
  type LibraryRepairAction,
  type LibraryRepairApplyResult,
  type LibraryRepairPlanItem,
  type LibraryRepairPreviewResult,
  type LibraryRepairRunDetail,
  type LibraryRepairRunItem,
} from '@/api/opsCenter'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useLongJob } from '@/composables/useLongJob'
import { useToast } from '@/composables/useToast'
import { DRIVE_ACCOUNT_READ, TASK_WRITE } from '@/constants/permissions'
import { useDriveAccountsQuery } from '@/hooks/queries/extensions'
import { formatBytes } from '@/lib/capacity'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatTime } from '@/lib/monitorOrganize'
import { hasPermission } from '@/lib/permission'
import { useAuthStore } from '@/stores/auth'

const props = defineProps<{
  initialMode?: 'repair' | 'variety_renumber'
  initialAccountId?: number | null
  initialPath?: string
}>()

const repairSubMode = ref<'repair' | 'variety_renumber'>(props.initialMode || 'repair')
watch(
  () => props.initialMode,
  (val) => {
    if (val === 'repair' || val === 'variety_renumber') {
      repairSubMode.value = val
    }
  },
)

const auth = useAuthStore()
const canWrite = computed(() => hasPermission(TASK_WRITE, auth.permissions))
const { toast } = useToast()
const { data: accountsData } = useDriveAccountsQuery(() => hasPermission(DRIVE_ACCOUNT_READ, auth.permissions))
const accounts = computed(() => (accountsData.value || []).filter((a) => a.enabled))

const form = reactive({
  account_id: (props.initialAccountId ?? null) as number | null,
  root: props.initialPath?.trim() || '/媒体库',
  scope: '',
  media_type: 'auto',
  do_rename: true,
  do_move: true,
  target_dir: '',
  do_scrape: false,
  scrape_overwrite: true,
  use_tmdb: true,
  ai_enabled: true,
  include_variety: false,
  variety_mode: 'date_seq' as 'auto' | 'date_seq' | 'slot' | 'tmdb_season' | 'keep_name',
  variety_extra_policy: 'same_season' as 'same_season' | 'season00' | 'exclude',
  ignore_path_prior: false,
  max_items: 200,
  cleanup_empty_dirs: true,
  refresh_strm: true,
  refresh_emby: false,
})

watch(
  () => [props.initialAccountId, props.initialPath] as const,
  ([accId, dirPath]) => {
    if (accId && accId > 0) form.account_id = accId
    if (dirPath && dirPath.trim()) {
      form.root = dirPath.trim()
      form.scope = ''
    }
  },
)

// 后端运行态轮询（GET /api/library-repair/state）
const remoteRunning = ref(false)
const activeBatches = ref<Array<Record<string, any>>>([])
let statePollTimer: ReturnType<typeof setInterval> | null = null

const JOB_STAGE_LABELS: Record<string, string> = {
  init: '初始化',
  scan: '扫描目录',
  identify: '识别归类',
  apply: '整理文件',
  cleanup_dirs: '清理空目录',
  refresh_strm: '重建 STRM',
  scrape: '定向重刮削',
  refresh_emby: '刷新 Emby/媒体库',
  done: '已完成',
}

function jobStageText(st: string) {
  return JOB_STAGE_LABELS[String(st || '').toLowerCase()] || st || '执行中'
}

function applyPreviewResultToView(res: LibraryRepairPreviewResult) {
  previewResult.value = res
  // A.4 硬约束：conflict / needs_confirm 默认绝不勾选
  planItems.value = (res.items || []).map((it) => ({
    ...it,
    selected: AUTO_SELECTABLE_ACTIONS.has(it.action) && it.selected !== false,
  }))
  activeTab.value = 'all'
  toast.success(`预览完成（计划 #${res.plan_id}）：共扫描 ${res.total_scanned} 个文件`)
}

async function applyExecuteResultToView(res: LibraryRepairApplyResult) {
  applyResult.value = res
  const scrapePart = typeof res.scraped === 'number' && res.scraped > 0 ? ` / 刮削 ${res.scraped}` : ''
  if (res.cancelled) {
    toast.info(`已安全停止（批次 #${res.batch_id}）：已完成移动 ${res.moved} / 改名 ${res.renamed}${scrapePart}（可回滚）`)
  } else if (res.circuit_broken) {
    toast.error(`已触发连续失败熔断（批次 #${res.batch_id}）：已完成 ${res.moved + res.renamed} / 失败 ${res.failed}`)
  } else if (res.ok) {
    toast.success(`重整完成（批次 #${res.batch_id}）：移动 ${res.moved} / 改名 ${res.renamed}${scrapePart}`)
  } else {
    toast.error(`重整存在失败项（失败 ${res.failed} / 冲突 ${res.conflicts}${res.scrape && res.scrape.ok === false ? ' / 刮削异常' : ''}）`)
  }
  await loadRuns()
}

async function pollRepairJobAdapter<TResult>(jobId: string) {
  const j = await fetchLibraryRepairJob<TResult>(jobId)
  return {
    finished: Boolean(j.finished),
    status: j.status,
    stage: j.stage,
    done: j.done,
    total: j.total,
    currentFile: j.current_file,
    message: j.message,
    result: j.result ?? undefined,
    error: j.error,
    cancelRequested: j.cancel_requested,
  }
}

const previewJob = useLongJob<LibraryRepairPreviewResult>({
  storageKey: 'library-repair-preview',
  label: '库内重整预览',
  module: 'library_repair',
  action: 'preview',
  pollIntervalMs: 800,
  pollJob: (id) => pollRepairJobAdapter<LibraryRepairPreviewResult>(id),
  onCancel: async (id) => {
    if (id) await cancelLibraryRepairJob(id)
  },
  onFinish: (res) => {
    applyPreviewResultToView(res)
    void refreshState()
  },
  onError: (msg) => {
    toast.error(msg || '库内重整预览失败')
    void refreshState()
  },
  onRecoveredFinish: () => {
    void refreshState()
  },
})

const applyJob = useLongJob<LibraryRepairApplyResult>({
  storageKey: 'library-repair-apply',
  label: '库内重整执行',
  module: 'library_repair',
  action: 'apply',
  pollIntervalMs: 800,
  pollJob: (id) => pollRepairJobAdapter<LibraryRepairApplyResult>(id),
  onCancel: async (id) => {
    if (id) await cancelLibraryRepairJob(id)
  },
  onFinish: async (res) => {
    await applyExecuteResultToView(res)
    void refreshState()
  },
  onError: (msg) => {
    toast.error(msg || '执行库内重整失败')
    void refreshState()
    void loadRuns()
  },
  onRecoveredFinish: () => {
    void refreshState()
    void loadRuns()
  },
})

let statePollInFlight = false
let statePollAbort: AbortController | null = null
let componentDisposed = false

async function refreshState() {
  if (componentDisposed || statePollInFlight) return
  statePollInFlight = true
  const controller = new AbortController()
  statePollAbort = controller
  try {
    const wasRunning = remoteRunning.value
    const st = await fetchLibraryRepairState(controller.signal)
    if (componentDisposed) return
    remoteRunning.value = Boolean(st?.running)
    activeBatches.value = Array.isArray(st?.active_batches) ? st.active_batches : []
    // 自动接管正在运行中的后台异步任务（刷新页面/跨标签打开即可实时看到真实进度）
    const activeJobs = Array.isArray(st?.active_jobs) ? st.active_jobs : []
    for (const j of activeJobs) {
      const startedMs = j.started_at ? Date.parse(j.started_at) : Date.now()
      const meta = {
        startedAtMs: Number.isFinite(startedMs) ? startedMs : Date.now(),
        stage: j.stage,
        done: j.done,
        total: j.total,
        message: j.message,
      }
      if (j.action === 'preview' && !previewJob.running.value) {
        previewJob.attachJob(j.job_id, meta)
      } else if (j.action === 'apply' && !applyJob.running.value) {
        applyJob.attachJob(j.job_id, meta)
      }
    }
    // 后台任务刚结束时自动刷新批次历史，无需手动刷新网页
    if (wasRunning && !remoteRunning.value) {
      void loadRuns()
    }
  } catch {
    // 轮询静默忽略瞬时抖动或组件卸载中止
  } finally {
    if (statePollAbort === controller) statePollAbort = null
    statePollInFlight = false
  }
}

const isBusy = computed(() => remoteRunning.value || previewJob.running.value || applyJob.running.value)

const previewResult = ref<LibraryRepairPreviewResult | null>(null)
const planItems = ref<LibraryRepairPlanItem[]>([])
const applyResult = ref<LibraryRepairApplyResult | null>(null)

type ActionTab = 'all' | 'move' | 'merge' | 'rename_only' | 'scrape_only' | 'conflict' | 'needs_confirm'
const activeTab = ref<ActionTab>('all')

const AUTO_SELECTABLE_ACTIONS = new Set<LibraryRepairAction>(['move', 'merge', 'rename_only', 'scrape_only'])
const RISKY_ACTIONS = new Set<LibraryRepairAction>(['conflict', 'needs_confirm'])

const ACTION_META: Record<LibraryRepairAction, { label: string; cls: string }> = {
  move: { label: '移动', cls: 'border-sky-500/35 bg-sky-500/12 text-sky-600 dark:text-sky-400' },
  merge: { label: '合并', cls: 'border-indigo-500/35 bg-indigo-500/12 text-indigo-600 dark:text-indigo-400' },
  rename_only: { label: '仅改名', cls: 'border-emerald-500/35 bg-emerald-500/12 text-emerald-600 dark:text-emerald-400' },
  scrape_only: { label: '仅重刮削', cls: 'border-violet-500/35 bg-violet-500/12 text-violet-600 dark:text-violet-400' },
  conflict: { label: '冲突', cls: 'border-rose-500/35 bg-rose-500/12 text-rose-600 dark:text-rose-400' },
  needs_confirm: { label: '待确认', cls: 'border-amber-500/35 bg-amber-500/12 text-amber-600 dark:text-amber-400' },
  same: { label: '无需变动', cls: 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.5)] text-[hsl(var(--muted-foreground))]' },
}

function stageLabel(stage?: string): string {
  const map: Record<string, string> = {
    tmdb: 'TMDB 校准',
    ai: 'AI 兜底',
    rule: '规则解析',
    manual: '人工纠正',
    scrape: '定向重刮削',
    move: '自定义移动',
    none: '未识别',
  }
  return map[String(stage || '').toLowerCase()] || stage || '-'
}

// A.3: `same` 只显示数字，不列行
const nonSameItems = computed(() => planItems.value.filter((it) => it.action !== 'same'))

const tabCounts = computed(() => {
  const s = previewResult.value?.summary
  return {
    all: nonSameItems.value.length,
    move: s?.move ?? nonSameItems.value.filter((i) => i.action === 'move').length,
    merge: s?.merge ?? nonSameItems.value.filter((i) => i.action === 'merge').length,
    rename_only: s?.rename_only ?? nonSameItems.value.filter((i) => i.action === 'rename_only').length,
    scrape_only: s?.scrape_only ?? nonSameItems.value.filter((i) => i.action === 'scrape_only').length,
    conflict: s?.conflict ?? nonSameItems.value.filter((i) => i.action === 'conflict').length,
    needs_confirm: s?.needs_confirm ?? nonSameItems.value.filter((i) => i.action === 'needs_confirm').length,
    same: s?.same ?? planItems.value.filter((i) => i.action === 'same').length,
  }
})

const filteredItems = computed(() => {
  if (activeTab.value === 'all') return nonSameItems.value
  return nonSameItems.value.filter((it) => it.action === activeTab.value)
})

const selectedItems = computed(() => nonSameItems.value.filter((it) => it.selected))

const selectedBreakdown = computed(() => {
  let move = 0
  let merge = 0
  let renameOnly = 0
  let scrapeOnly = 0
  let conflict = 0
  let needsConfirm = 0
  for (const it of selectedItems.value) {
    if (it.action === 'move') move++
    else if (it.action === 'merge') merge++
    else if (it.action === 'rename_only') renameOnly++
    else if (it.action === 'scrape_only') scrapeOnly++
    else if (it.action === 'conflict') conflict++
    else if (it.action === 'needs_confirm') needsConfirm++
  }
  const skippedConflict = Math.max(0, tabCounts.value.conflict - conflict)
  return { move, merge, renameOnly, scrapeOnly, conflict, needsConfirm, skippedConflict }
})

const hasRiskySelected = computed(
  () => selectedBreakdown.value.conflict > 0 || selectedBreakdown.value.needsConfirm > 0,
)

// A.4 硬约束：conflict 与 needs_confirm 绝不允许被「全选」勾中
function toggleSelectAllSafe(checked: boolean) {
  for (const it of filteredItems.value) {
    if (RISKY_ACTIONS.has(it.action)) {
      if (!checked) it.selected = false
      continue
    }
    if (AUTO_SELECTABLE_ACTIONS.has(it.action)) {
      it.selected = checked
    }
  }
}

function toggleItem(it: LibraryRepairPlanItem) {
  it.selected = !it.selected
}

const totalReportedItems = computed(() => Number(previewResult.value?.item_total ?? planItems.value.length))
const isTruncated = computed(() => totalReportedItems.value > planItems.value.length)

async function handlePreview() {
  if (isBusy.value) return
  if (!form.do_rename && !form.do_move && !form.do_scrape) {
    toast.error('请至少勾选「重新命名」「移动位置」「重新刮削」中的一项操作')
    return
  }
  applyResult.value = null
  try {
    await previewJob.run(() =>
      previewLibraryRepair({
        account_id: form.account_id || undefined,
        root: form.root.trim() || '/媒体库',
        scope: form.scope.trim() || undefined,
        media_type: form.media_type,
        do_rename: form.do_rename,
        do_move: form.do_move,
        target_dir: form.do_move ? form.target_dir.trim() || undefined : undefined,
        do_scrape: form.do_scrape,
        scrape_overwrite: form.scrape_overwrite,
        use_tmdb: form.use_tmdb,
        ai_enabled: form.ai_enabled,
        include_variety: form.include_variety,
        variety_mode: form.include_variety ? form.variety_mode : undefined,
        variety_extra_policy: form.include_variety ? form.variety_extra_policy : undefined,
        ignore_path_prior: form.ignore_path_prior,
        max_items: Math.max(1, Math.min(1000, Number(form.max_items) || 200)),
        async_mode: true,
      }),
    )
  } catch (err) {
    toast.error(extractErrorMessage(err, '库内重整预览失败'))
  } finally {
    void refreshState()
  }
}

// 执行二次确认弹窗
const confirmApplyOpen = ref(false)
const riskyDoubleConfirmed = ref(false)

function openApplyConfirm() {
  if (!previewResult.value || selectedItems.value.length === 0 || isBusy.value) return
  riskyDoubleConfirmed.value = false
  confirmApplyOpen.value = true
}

async function confirmExecuteApply() {
  if (!previewResult.value || selectedItems.value.length === 0) return
  if (hasRiskySelected.value && !riskyDoubleConfirmed.value) {
    toast.error('已手动勾选冲突/待确认项，请先勾选二次风险确认')
    return
  }
  confirmApplyOpen.value = false
  try {
    const payloadItems = selectedItems.value.map((it) => ({ ...it }))
    await applyJob.run(() =>
      applyLibraryRepair({
        plan_id: previewResult.value!.plan_id,
        items: payloadItems,
        root: previewResult.value!.root,
        target_dir: previewResult.value!.target_dir || (form.do_move ? form.target_dir.trim() || undefined : undefined),
        account_id: previewResult.value!.account_id,
        dry_run: false,
        cleanup_empty_dirs: form.cleanup_empty_dirs,
        refresh_strm: form.refresh_strm,
        refresh_emby: form.refresh_emby,
        do_scrape: form.do_scrape,
        scrape_overwrite: form.scrape_overwrite,
        download_images: true,
        async_mode: true,
      }),
    )
  } catch (err) {
    toast.error(extractErrorMessage(err, '执行库内重整失败'))
  } finally {
    void refreshState()
  }
}

// 批次历史与行展开 + 回滚
const runs = ref<LibraryRepairRunItem[]>([])
const runsLoading = ref(false)
const expandedBatchId = ref<number | null>(null)
const runDetailsMap = reactive<Record<number, LibraryRepairRunDetail>>({})
const loadingDetailId = ref<number | null>(null)
const rollbackTarget = ref<LibraryRepairRunItem | null>(null)
const rollingBackId = ref<number | null>(null)

async function loadRuns() {
  runsLoading.value = true
  try {
    const res = await fetchLibraryRepairRuns(30)
    runs.value = res.items || []
  } catch (err) {
    toast.error(extractErrorMessage(err, '加载重整历史失败'))
  } finally {
    runsLoading.value = false
  }
}

async function toggleRunDetail(batchId: number) {
  if (expandedBatchId.value === batchId) {
    expandedBatchId.value = null
    return
  }
  expandedBatchId.value = batchId
  if (runDetailsMap[batchId]) return
  loadingDetailId.value = batchId
  try {
    runDetailsMap[batchId] = await fetchLibraryRepairRunDetail(batchId)
  } catch (err) {
    toast.error(extractErrorMessage(err, '加载批次明细失败'))
  } finally {
    loadingDetailId.value = null
  }
}

async function confirmRollback() {
  const target = rollbackTarget.value
  if (!target) return
  rollbackTarget.value = null
  rollingBackId.value = target.batch_id
  try {
    const res = await rollbackLibraryRepairRun(target.batch_id, true)
    if (res.ok) {
      toast.success(`批次 #${target.batch_id} 回滚完成：还原 ${res.restored} 个文件`)
    } else {
      toast.error(`批次 #${target.batch_id} 部分回滚：还原 ${res.restored} / 失败 ${res.failed}`)
    }
    delete runDetailsMap[target.batch_id]
    await loadRuns()
  } catch (err) {
    toast.error(extractErrorMessage(err, '回滚批次失败'))
  } finally {
    rollingBackId.value = null
  }
}

onMounted(() => {
  previewJob.restoreIfActive()
  applyJob.restoreIfActive()
  void refreshState()
  void loadRuns()
  statePollTimer = setInterval(() => void refreshState(), 8000)
})

onBeforeUnmount(() => {
  componentDisposed = true
  if (statePollTimer !== null) {
    clearInterval(statePollTimer)
    statePollTimer = null
  }
  if (statePollAbort) {
    statePollAbort.abort()
    statePollAbort = null
  }
})
</script>

<template>
  <div class="space-y-5">
    <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.2)] px-3.5 py-2 text-xs text-[hsl(var(--muted-foreground))]">
      <span class="font-medium text-[hsl(var(--foreground))]">定位说明：</span>
      「库内重整」专治<strong>已入库旧目录</strong>（修复命名混乱、同剧分家、指定文件夹重命名/移动/定向重刮削，或存量综艺一键槽位重编）；日常新文件持续入库请用<strong>「整理任务」</strong>，全库批量补刮 .nfo 与海报请前往<strong>「媒体库与刮削补全」</strong>。
    </div>
    <!-- 库内重整工具切换：常规库内重整 / 存量综艺重编号 -->
    <div class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-2">
      <div class="flex flex-wrap items-center gap-1.5">
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium transition-colors cursor-pointer"
          :class="
            repairSubMode === 'repair'
              ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))] shadow-xs'
              : 'text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))]'
          "
          @click="repairSubMode = 'repair'"
        >
          <FolderSync class="h-3.5 w-3.5" />
          常规库内重整（移动 / 合并 / TMDB）
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium transition-colors cursor-pointer"
          :class="
            repairSubMode === 'variety_renumber'
              ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))] shadow-xs'
              : 'text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))]'
          "
          @click="repairSubMode = 'variety_renumber'"
        >
          <ListOrdered class="h-3.5 w-3.5" />
          存量综艺重编号（Emby 槽位 / 连续编号）
        </button>
      </div>
      <span class="px-2 text-[11px] text-[hsl(var(--muted-foreground))]">
        {{ repairSubMode === 'variety_renumber' ? '支持实时进度条与安全停止，专用于存量综艺集号重编' : '支持整库扫描归类、人工勾选执行与批次一键回滚' }}
      </span>
    </div>

    <VarietyRenumberPanel v-show="repairSubMode === 'variety_renumber'" />

    <div v-show="repairSubMode === 'repair'" class="space-y-5">
    <!-- 运行态互斥横幅 -->
    <div
      v-if="remoteRunning && !previewJob.running.value && !applyJob.running.value"
      class="flex items-center gap-2.5 rounded-xl border border-amber-500/40 bg-amber-500/10 px-4 py-3 text-xs text-amber-700 dark:text-amber-300"
    >
      <Loader2 class="h-4 w-4 shrink-0 animate-spin" />
      <span>另一批次正在执行（{{ activeBatches.map((b) => `${b.root || '/媒体库'}:${b.action || 'running'}`).join(' / ') || 'library_repair' }}），预览与执行按钮已暂时锁定。</span>
    </div>

    <!-- 长任务进度条（异步受控线程池 + 实时阶段/百分比/ETA/安全停止） -->
    <div
      v-if="previewJob.running.value || applyJob.running.value"
      class="rounded-xl border border-[hsl(var(--primary)/0.35)] bg-[hsl(var(--primary)/0.08)] p-3.5 text-xs space-y-2"
    >
      <div class="flex flex-wrap items-center justify-between gap-2 font-medium">
        <span class="flex items-center gap-2 min-w-0">
          <Loader2 class="h-4 w-4 shrink-0 animate-spin text-[hsl(var(--primary))]" />
          <span class="shrink-0 rounded bg-[hsl(var(--primary)/0.15)] px-1.5 py-0.5 text-[10px] font-semibold text-[hsl(var(--primary))]">
            {{ jobStageText(previewJob.running.value ? previewJob.stage.value : applyJob.stage.value) }}
          </span>
          <span class="truncate">
            {{ previewJob.running.value ? previewJob.message.value : applyJob.message.value }}
          </span>
        </span>
        <div class="flex shrink-0 items-center gap-2 text-[11px] text-[hsl(var(--muted-foreground))]">
          <span v-if="(previewJob.running.value ? previewJob.total.value : applyJob.total.value) > 0" class="font-mono">
            {{ previewJob.running.value ? previewJob.done.value : applyJob.done.value }}/{{ previewJob.running.value ? previewJob.total.value : applyJob.total.value }}
          </span>
          <span
            v-if="(previewJob.running.value ? previewJob.percent.value : applyJob.percent.value) !== null"
            class="font-mono font-semibold text-[hsl(var(--foreground))]"
          >
            {{ previewJob.running.value ? previewJob.percent.value : applyJob.percent.value }}%
          </span>
          <span>已用 {{ previewJob.running.value ? previewJob.elapsedSec.value : applyJob.elapsedSec.value }}s</span>
          <span v-if="previewJob.running.value ? previewJob.etaSec.value : applyJob.etaSec.value">
            预计剩余 {{ previewJob.running.value ? previewJob.etaSec.value : applyJob.etaSec.value }}s
          </span>
          <button
            type="button"
            class="rounded-md border border-rose-500/40 bg-rose-500/10 px-2 py-0.5 text-[11px] font-medium text-rose-600 hover:bg-rose-500/20 disabled:opacity-50 dark:text-rose-400 cursor-pointer"
            :disabled="previewJob.running.value ? previewJob.cancelRequested.value : applyJob.cancelRequested.value"
            @click="previewJob.running.value ? previewJob.cancel() : applyJob.cancel()"
          >
            {{ (previewJob.running.value ? previewJob.cancelRequested.value : applyJob.cancelRequested.value) ? '正在停止...' : '安全停止' }}
          </button>
        </div>
      </div>
      <div class="h-1.5 w-full overflow-hidden rounded-full bg-[hsl(var(--muted))]">
        <div
          v-if="(previewJob.running.value ? previewJob.percent.value : applyJob.percent.value) !== null"
          class="h-full rounded-full bg-[hsl(var(--primary))] transition-all duration-300"
          :style="{ width: `${previewJob.running.value ? previewJob.percent.value : applyJob.percent.value}%` }"
        />
        <div
          v-else
          class="h-full w-2/5 animate-pulse rounded-full bg-[hsl(var(--primary)/0.75)]"
        />
      </div>
    </div>

    <!-- 1. 扫描参数表单 -->
    <div class="mp-card p-4 space-y-4">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h3 class="flex items-center gap-1.5 text-sm font-semibold text-[hsl(var(--foreground))]">
            <Wrench class="h-4 w-4 text-[hsl(var(--primary))]" />
            扫描范围与识别选项
          </h3>
          <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
            只读预览媒体库差异后由人工勾选执行，保留完整批次台账并支持一键回滚。
          </p>
        </div>
        <Button size="sm" variant="ghost" @click="refreshState(); loadRuns()">
          <RefreshCw class="mr-1 h-3.5 w-3.5" />
          刷新状态
        </Button>
      </div>

      <div class="grid gap-3 sm:grid-cols-2 lg:grid-cols-5">
        <div class="space-y-1">
          <label class="text-xs text-[hsl(var(--muted-foreground))]">网盘账号</label>
          <select
            v-model="form.account_id"
            class="h-9 w-full rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 text-xs"
          >
            <option :value="null">默认可用账号</option>
            <option v-for="acc in accounts" :key="acc.id" :value="acc.id">{{ acc.name }}（{{ acc.drive_type }}）</option>
          </select>
        </div>
        <div class="space-y-1">
          <label class="text-xs text-[hsl(var(--muted-foreground))]">根目录</label>
          <Input v-model="form.root" placeholder="/媒体库" class="h-9 text-xs" />
        </div>
        <div class="space-y-1">
          <label class="text-xs text-[hsl(var(--muted-foreground))]">范围（可选）</label>
          <Input v-model="form.scope" placeholder="留空=整库" class="h-9 text-xs" />
        </div>
        <div class="space-y-1">
          <label class="text-xs text-[hsl(var(--muted-foreground))]">媒体类型</label>
          <select
            v-model="form.media_type"
            class="h-9 w-full rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 text-xs"
          >
            <option value="auto">全部（自动）</option>
            <option value="movie">电影</option>
            <option value="tv">剧集</option>
          </select>
        </div>
        <div class="space-y-1">
          <label class="text-xs text-[hsl(var(--muted-foreground))]">最大扫描数</label>
          <Input v-model.number="form.max_items" type="number" min="1" max="1000" class="h-9 text-xs" />
        </div>
      </div>

      <!-- 三大独立可选动作开关：重新命名 + 移动位置（含自定义目标目录）+ 重新刮削 -->
      <div class="rounded-xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--muted)/0.25)] p-3 space-y-2.5 text-xs">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <span class="font-medium text-[hsl(var(--foreground))]">执行动作（三项可自由组合，至少勾选一项）</span>
          <span class="text-[11px] text-[hsl(var(--muted-foreground))]">支持只重刮削、只原地改名、只移动位置或三合一</span>
        </div>
        <div class="grid gap-3 md:grid-cols-3">
          <label class="flex cursor-pointer items-start gap-2 rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--background)/0.75)] p-2.5">
            <input v-model="form.do_rename" type="checkbox" class="mt-0.5 rounded" />
            <div class="min-w-0">
              <div class="font-medium text-[hsl(var(--foreground))]">重新命名</div>
              <div class="text-[11px] text-[hsl(var(--muted-foreground))]">按 TMDB / AI 识别结果规范视频文件名</div>
            </div>
          </label>
          <div class="rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--background)/0.75)] p-2.5 space-y-2">
            <label class="flex cursor-pointer items-start gap-2">
              <input v-model="form.do_move" type="checkbox" class="mt-0.5 rounded" />
              <div class="min-w-0">
                <div class="font-medium text-[hsl(var(--foreground))]">移动位置</div>
                <div class="text-[11px] text-[hsl(var(--muted-foreground))]">归入标准媒体库目录，或移动到下方自定义目录</div>
              </div>
            </label>
            <Input
              v-if="form.do_move"
              v-model="form.target_dir"
              placeholder="自定义目标目录（留空=按标准媒体库归档）"
              class="h-8 text-xs"
            />
          </div>
          <div class="rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--background)/0.75)] p-2.5 space-y-2">
            <label class="flex cursor-pointer items-start gap-2">
              <input v-model="form.do_scrape" type="checkbox" class="mt-0.5 rounded" />
              <div class="min-w-0">
                <div class="font-medium text-[hsl(var(--foreground))]">重新刮削（NFO + 海报）</div>
                <div class="text-[11px] text-[hsl(var(--muted-foreground))]">仅对本批次选中文件精准重刮削，不扫整库</div>
              </div>
            </label>
            <label v-if="form.do_scrape" class="inline-flex cursor-pointer items-center gap-1.5 pl-5 text-[11px] text-[hsl(var(--muted-foreground))]">
              <input v-model="form.scrape_overwrite" type="checkbox" class="rounded" />
              强制覆盖已有 NFO 与海报/剧照
            </label>
          </div>
        </div>
      </div>

      <div class="flex flex-wrap items-center justify-between gap-3 pt-1">
        <div class="flex flex-wrap items-center gap-4 text-xs text-[hsl(var(--foreground))]">
          <label class="inline-flex cursor-pointer items-center gap-1.5">
            <input v-model="form.use_tmdb" type="checkbox" class="rounded" />
            启用 TMDB 校准
          </label>
          <label class="inline-flex cursor-pointer items-center gap-1.5">
            <input v-model="form.ai_enabled" type="checkbox" class="rounded" />
            启用 AI 兜底
          </label>
          <label class="inline-flex cursor-pointer items-center gap-1.5">
            <input v-model="form.include_variety" type="checkbox" class="rounded" />
            包含综艺目录
          </label>
          <label class="inline-flex cursor-pointer items-center gap-1.5" title="忽略源目录名路径先验，完全按 TMDB/规则重新归类">
            <input v-model="form.ignore_path_prior" type="checkbox" class="rounded" />
            忽略路径先验
          </label>
        </div>

        <Button size="sm" :disabled="isBusy" @click="handlePreview">
          <Loader2 v-if="previewJob.running.value" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
          <FolderSync v-else class="mr-1.5 h-3.5 w-3.5" />
          {{ remoteRunning ? '另一批次正在执行' : previewJob.running.value ? '预览扫描中...' : '生成预览差异' }}
        </Button>
      </div>

      <!-- 勾选「包含综艺目录」后展开的综艺改名模式与加更/先导片去向 -->
      <div
        v-if="form.include_variety && form.do_rename"
        class="grid gap-3 rounded-xl border border-amber-500/25 bg-amber-500/5 p-3 text-xs sm:grid-cols-2"
      >
        <div class="space-y-1">
          <label class="font-medium text-[hsl(var(--foreground))]">综艺改名模式（支持原地改名与归档改名）</label>
          <select
            v-model="form.variety_mode"
            class="h-8 w-full rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 text-xs"
          >
            <option value="date_seq">按发布时间顺序独立编集（推荐 · S04E01..E40 不折叠上下/加更）</option>
            <option value="tmdb_season">TMDB 全季与特别篇精准归档（按播出日期+标题对齐 S00E131 / Season 00）</option>
            <option value="slot">Emby 稳定槽位编号（S04E0101 / E0110 / E0140 / E0145）</option>
            <option value="keep_name">仅整理目录结构，保留原文件名</option>
          </select>
        </div>
        <div class="space-y-1">
          <label class="font-medium text-[hsl(var(--foreground))]">先导片 / 加更 / 还有加更 / 超前彩蛋去向</label>
          <select
            v-model="form.variety_extra_policy"
            class="h-8 w-full rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 text-xs"
          >
            <option value="same_season">留在当前正片季，按发布日期独立排序</option>
            <option value="season00">单独归入 Season 00 特别篇（S00E01..）</option>
            <option value="exclude">跳过不改名（保留原样）</option>
          </select>
        </div>
      </div>
    </div>

    <!-- 2. 预览结果区 -->
    <div v-if="previewResult" class="mp-card overflow-hidden">
      <!-- 6 计数标签条（same 仅展示数字不列行） -->
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-[hsl(var(--border))] px-4 py-3">
        <div class="flex flex-wrap items-center gap-1.5 text-xs">
          <button
            v-for="tab in ([
              { key: 'all', label: `全部变动 (${tabCounts.all})` },
              { key: 'move', label: `移动 (${tabCounts.move})` },
              { key: 'merge', label: `合并 (${tabCounts.merge})` },
              { key: 'rename_only', label: `仅改名 (${tabCounts.rename_only})` },
              { key: 'scrape_only', label: `仅重刮削 (${tabCounts.scrape_only})` },
              { key: 'conflict', label: `冲突 (${tabCounts.conflict})` },
              { key: 'needs_confirm', label: `待确认 (${tabCounts.needs_confirm})` },
            ] as Array<{ key: ActionTab; label: string }>)"
            :key="tab.key"
            type="button"
            class="rounded-full border px-2.5 py-1 transition-colors cursor-pointer"
            :class="
              activeTab === tab.key
                ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.12)] font-medium text-[hsl(var(--primary))]'
                : 'border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))]'
            "
            @click="activeTab = tab.key"
          >
            {{ tab.label }}
          </button>
          <span class="ml-1 rounded-full bg-emerald-500/10 px-2.5 py-1 text-[11px] font-medium text-emerald-600 dark:text-emerald-400">
            已规范无需变动：{{ tabCounts.same }}
          </span>
        </div>

        <div class="flex flex-wrap items-center gap-2 text-xs text-[hsl(var(--muted-foreground))]">
          <span>
            计划 #{{ previewResult.plan_id }} · 显示 {{ planItems.length }} / 共 {{ totalReportedItems }} 行
          </span>
          <span v-if="isTruncated" class="text-amber-600 dark:text-amber-400">
            （已截断，请调大 max_items 或限定范围）
          </span>
        </div>
      </div>

      <!-- 工具栏 -->
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.25)] px-4 py-2 text-xs">
        <div class="flex flex-wrap items-center gap-2">
          <Button size="sm" variant="ghost" class="h-7 text-xs" @click="toggleSelectAllSafe(true)">
            全选安全项（不含冲突/待确认）
          </Button>
          <Button size="sm" variant="ghost" class="h-7 text-xs" @click="toggleSelectAllSafe(false)">
            取消全选
          </Button>
        </div>
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">
          已勾选 <strong class="text-[hsl(var(--foreground))]">{{ selectedItems.length }}</strong> 项（冲突与待确认仅允许逐条手动勾选）
        </div>
      </div>

      <!-- 差异表格（390px 可横滑） -->
      <div v-if="!filteredItems.length" class="py-10 text-center text-xs text-[hsl(var(--muted-foreground))]">
        当前页签下无待处理条目（已规范 {{ tabCounts.same }} 个文件）
      </div>
      <div v-else class="max-h-[460px] overflow-auto">
        <table class="mp-table w-full min-w-[780px] text-left text-xs">
          <thead class="sticky top-0 z-10 bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]">
            <tr>
              <th class="w-10 px-3 py-2">选</th>
              <th class="w-20 px-2 py-2">动作</th>
              <th class="px-2 py-2">现路径</th>
              <th class="px-2 py-2">目标路径</th>
              <th class="w-20 px-2 py-2 text-right">大小</th>
              <th class="w-24 px-2 py-2">识别来源</th>
              <th class="w-16 px-2 py-2 text-right">置信度</th>
              <th class="px-2 py-2">原因</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-[hsl(var(--border)/0.5)]">
            <tr
              v-for="it in filteredItems"
              :key="`${it.src_fid}:${it.src_path}`"
              class="hover:bg-[hsl(var(--accent)/0.35)]"
            >
              <td class="px-3 py-2">
                <button
                  type="button"
                  class="text-[hsl(var(--primary))] cursor-pointer"
                  :aria-label="`选择 ${it.old_name}`"
                  @click="toggleItem(it)"
                >
                  <CheckSquare v-if="it.selected" class="h-4 w-4" />
                  <Square v-else class="h-4 w-4 text-[hsl(var(--muted-foreground))]" />
                </button>
              </td>
              <td class="whitespace-nowrap px-2 py-2">
                <span
                  class="inline-flex rounded-full border px-2 py-0.5 text-[11px] font-medium"
                  :class="ACTION_META[it.action]?.cls || ACTION_META.same.cls"
                >
                  {{ ACTION_META[it.action]?.label || it.action }}
                </span>
              </td>
              <td class="max-w-[240px] truncate px-2 py-2 font-mono text-[11px] text-rose-600/90 dark:text-rose-400" :title="it.src_path">
                {{ it.src_path }}
              </td>
              <td class="max-w-[240px] truncate px-2 py-2 font-mono text-[11px] text-emerald-600 dark:text-emerald-400" :title="it.dst_path">
                {{ it.dst_path }}
              </td>
              <td class="whitespace-nowrap px-2 py-2 text-right text-[hsl(var(--muted-foreground))]">
                {{ formatBytes(it.size || 0) }}
              </td>
              <td class="whitespace-nowrap px-2 py-2 text-[hsl(var(--muted-foreground))]">
                {{ stageLabel(it.stage) }}
              </td>
              <td class="whitespace-nowrap px-2 py-2 text-right font-mono">
                {{ Number.isFinite(it.confidence) ? `${Math.round(it.confidence * 100)}%` : '-' }}
              </td>
              <td class="max-w-[200px] truncate px-2 py-2 text-[11px] text-[hsl(var(--muted-foreground))]" :title="it.reason">
                {{ it.reason || '-' }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <!-- 底部执行栏 -->
      <div class="flex flex-wrap items-center justify-between gap-3 border-t border-[hsl(var(--border))] px-4 py-3 text-xs">
        <div class="flex flex-wrap items-center gap-4">
          <label class="inline-flex cursor-pointer items-center gap-1.5">
            <input v-model="form.cleanup_empty_dirs" type="checkbox" class="rounded" />
            清理空目录
          </label>
          <label class="inline-flex cursor-pointer items-center gap-1.5">
            <input v-model="form.refresh_strm" type="checkbox" class="rounded" />
            完成后同步 STRM
          </label>
          <label class="inline-flex cursor-pointer items-center gap-1.5">
            <input v-model="form.refresh_emby" type="checkbox" class="rounded" />
            刷新 Emby/媒体库
          </label>
        </div>

        <Button
          v-if="canWrite"
          size="sm"
          :disabled="isBusy || selectedItems.length === 0"
          @click="openApplyConfirm"
        >
          <Loader2 v-if="applyJob.running.value" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
          <Play v-else class="mr-1.5 h-3.5 w-3.5" />
          {{ remoteRunning ? '另一批次正在执行' : `执行所选 ${selectedItems.length} 项` }}
        </Button>
      </div>
    </div>

    <!-- 3. 执行结果区 -->
    <div v-if="applyResult" class="mp-card p-4 space-y-3 text-xs">
      <div class="flex items-center justify-between gap-2">
        <div class="flex items-center gap-2 text-sm font-semibold">
          <CheckCircle2 v-if="applyResult.ok" class="h-4 w-4 text-emerald-500" />
          <AlertTriangle v-else class="h-4 w-4 text-rose-500" />
          <span>执行结果（批次 #{{ applyResult.batch_id }} · {{ applyResult.elapsed_ms }} ms）</span>
        </div>
        <Button size="sm" variant="ghost" @click="applyResult = null">关闭</Button>
      </div>

      <div class="grid grid-cols-2 gap-2.5 sm:grid-cols-4 lg:grid-cols-7">
        <div class="rounded-xl bg-[hsl(var(--muted)/0.4)] p-2.5">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">移动</div>
          <div class="mt-0.5 text-base font-bold text-sky-500">{{ applyResult.moved }}</div>
        </div>
        <div class="rounded-xl bg-[hsl(var(--muted)/0.4)] p-2.5">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">仅改名</div>
          <div class="mt-0.5 text-base font-bold text-emerald-500">{{ applyResult.renamed }}</div>
        </div>
        <div class="rounded-xl bg-[hsl(var(--muted)/0.4)] p-2.5">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">重刮削</div>
          <div class="mt-0.5 text-base font-bold text-violet-500">{{ applyResult.scraped ?? 0 }}</div>
        </div>
        <div class="rounded-xl bg-[hsl(var(--muted)/0.4)] p-2.5">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">跳过</div>
          <div class="mt-0.5 text-base font-bold">{{ applyResult.skipped }}</div>
        </div>
        <div class="rounded-xl bg-[hsl(var(--muted)/0.4)] p-2.5">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">失败</div>
          <div class="mt-0.5 text-base font-bold text-rose-500">{{ applyResult.failed }}</div>
        </div>
        <div class="rounded-xl bg-[hsl(var(--muted)/0.4)] p-2.5">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">冲突</div>
          <div class="mt-0.5 text-base font-bold text-amber-500">{{ applyResult.conflicts }}</div>
        </div>
        <div class="rounded-xl bg-[hsl(var(--muted)/0.4)] p-2.5">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">清空空目录</div>
          <div class="mt-0.5 text-base font-bold">{{ applyResult.cleaned_empty_dirs?.length ?? 0 }}</div>
        </div>
      </div>

      <div v-if="applyResult.strm && Object.keys(applyResult.strm).length" class="rounded-xl bg-[hsl(var(--muted)/0.35)] px-3 py-2 text-[11px] text-[hsl(var(--muted-foreground))]">
        STRM 同步：新增 {{ applyResult.strm.added ?? applyResult.strm.added_files ?? 0 }} / 更新 {{ applyResult.strm.updated ?? applyResult.strm.updated_files ?? 0 }} / 清理 {{ applyResult.strm.removed ?? applyResult.strm.removed_files ?? 0 }} / 总计 {{ applyResult.strm.total_files ?? applyResult.strm.generated_files ?? 0 }}
      </div>

      <div
        v-if="applyResult.scrape && Object.keys(applyResult.scrape).length"
        class="rounded-xl px-3 py-2 text-[11px]"
        :class="
          applyResult.scrape.ok === false
            ? 'border border-amber-500/40 bg-amber-500/10 text-amber-700 dark:text-amber-300'
            : 'bg-violet-500/10 text-violet-700 dark:text-violet-300'
        "
      >
        定向重刮削：匹配 {{ applyResult.scrape.matched ?? 0 }} / 完成 {{ applyResult.scrape.scraped ?? 0 }} / 失败 {{ applyResult.scrape.failed ?? 0 }}
        <span v-if="applyResult.scrape.message">（{{ applyResult.scrape.message }}）</span>
      </div>

      <div
        v-if="applyResult.emby_refresh && Object.keys(applyResult.emby_refresh).length"
        class="rounded-xl bg-[hsl(var(--muted)/0.35)] px-3 py-2 text-[11px] text-[hsl(var(--muted-foreground))]"
      >
        媒体库刷新：触发 {{ applyResult.emby_refresh.triggered ?? 0 }} / 失败 {{ applyResult.emby_refresh.failed ?? 0 }}
      </div>

      <div
        v-if="!applyResult.ok && applyResult.errors?.length"
        class="rounded-xl border border-rose-500/40 bg-rose-500/10 p-3 text-rose-600 dark:text-rose-400 space-y-1"
      >
        <div class="font-semibold">执行错误（前 5 条）：</div>
        <div v-for="(err, idx) in applyResult.errors.slice(0, 5)" :key="idx" class="font-mono text-[11px] break-all">
          {{ idx + 1 }}. {{ err }}
        </div>
      </div>
    </div>

    <!-- 4. 批次历史 -->
    <div class="mp-card p-4 space-y-3">
      <div class="flex items-center justify-between">
        <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">重整批次历史与回滚</h3>
        <Button size="sm" variant="outline" :disabled="runsLoading" @click="loadRuns">
          <RefreshCw class="mr-1 h-3.5 w-3.5" :class="runsLoading ? 'animate-spin' : ''" />
          刷新
        </Button>
      </div>

      <div v-if="!runs.length && !runsLoading" class="py-8 text-center text-xs text-[hsl(var(--muted-foreground))]">
        暂无库内重整执行记录
      </div>
      <div v-else class="overflow-x-auto">
        <table class="mp-table w-full min-w-[680px] text-left text-xs">
          <thead class="border-b border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))]">
            <tr>
              <th class="w-8 py-2"></th>
              <th class="py-2 pr-3">批次号</th>
              <th class="py-2 pr-3">时间</th>
              <th class="py-2 pr-3">账号 / 根目录</th>
              <th class="py-2 pr-3">移动 / 改名 / 失败</th>
              <th class="py-2 pr-3">摘要</th>
              <th class="py-2 text-right">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-[hsl(var(--border)/0.45)]">
            <template v-for="run in runs" :key="run.batch_id">
              <tr class="hover:bg-[hsl(var(--accent)/0.35)]">
                <td class="py-2.5">
                  <button
                    type="button"
                    class="rounded p-1 text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                    :aria-label="`展开批次 #${run.batch_id}`"
                    @click="toggleRunDetail(run.batch_id)"
                  >
                    <ChevronDown v-if="expandedBatchId === run.batch_id" class="h-3.5 w-3.5" />
                    <ChevronRight v-else class="h-3.5 w-3.5" />
                  </button>
                </td>
                <td class="whitespace-nowrap py-2.5 pr-3 font-mono font-medium">
                  #{{ run.batch_id }}
                  <span v-if="run.action === 'rollback'" class="ml-1 rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] text-amber-600">回滚</span>
                  <span v-if="run.rolled_back" class="ml-1 rounded bg-muted px-1.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">已回滚</span>
                </td>
                <td class="whitespace-nowrap py-2.5 pr-3 text-[hsl(var(--muted-foreground))]">
                  {{ run.created_at ? formatTime(run.created_at) : '-' }}
                </td>
                <td class="whitespace-nowrap py-2.5 pr-3">
                  {{ run.account_name || '-' }} · <span class="font-mono text-[11px]">{{ run.root }}</span>
                </td>
                <td class="whitespace-nowrap py-2.5 pr-3">
                  <span class="text-sky-500 font-medium">{{ run.moved }}</span> /
                  <span class="text-emerald-500 font-medium">{{ run.renamed }}</span> /
                  <span class="text-rose-500 font-medium">{{ run.failed }}</span>
                </td>
                <td class="max-w-xs truncate py-2.5 pr-3 text-[hsl(var(--muted-foreground))]" :title="run.summary">
                  {{ run.summary || '-' }}
                </td>
                <td class="whitespace-nowrap py-2.5 text-right">
                  <Button
                    v-if="canWrite && run.action === 'apply' && !run.rolled_back && (run.moved + run.renamed) > 0"
                    size="sm"
                    variant="outline"
                    :disabled="rollingBackId === run.batch_id"
                    @click="rollbackTarget = run"
                  >
                    <Loader2 v-if="rollingBackId === run.batch_id" class="mr-1 h-3.5 w-3.5 animate-spin" />
                    <RotateCcw v-else class="mr-1 h-3.5 w-3.5" />
                    回滚此批次
                  </Button>
                </td>
              </tr>

              <!-- 展开明细 -->
              <tr v-if="expandedBatchId === run.batch_id" class="bg-[hsl(var(--muted)/0.25)]">
                <td colspan="7" class="px-4 py-3">
                  <div v-if="loadingDetailId === run.batch_id" class="flex items-center gap-2 text-xs text-[hsl(var(--muted-foreground))]">
                    <Loader2 class="h-3.5 w-3.5 animate-spin" />
                    加载批次明细...
                  </div>
                  <div v-else-if="runDetailsMap[run.batch_id]" class="space-y-2 text-[11px]">
                    <div v-if="runDetailsMap[run.batch_id].strm && Object.keys(runDetailsMap[run.batch_id].strm || {}).length" class="text-[hsl(var(--muted-foreground))]">
                      STRM 结果：{{ JSON.stringify(runDetailsMap[run.batch_id].strm) }}
                    </div>
                    <div v-if="runDetailsMap[run.batch_id].records?.length" class="max-h-52 overflow-auto rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--card))] divide-y divide-[hsl(var(--border)/0.45)] font-mono">
                      <div
                        v-for="(rec, idx) in runDetailsMap[run.batch_id].records"
                        :key="idx"
                        class="px-2.5 py-1.5"
                      >
                        <span class="text-rose-500">{{ rec.src_path }}</span>
                        <span class="mx-1.5 text-[hsl(var(--muted-foreground))]">→</span>
                        <span class="text-emerald-600 dark:text-emerald-400">{{ rec.dst_path }}</span>
                      </div>
                    </div>
                    <div v-else class="text-[hsl(var(--muted-foreground))]">该批次无文件移动记录</div>
                  </div>
                </td>
              </tr>
            </template>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 执行二次确认弹窗 -->
    <Teleport to="body">
      <div
        v-if="confirmApplyOpen"
        class="fixed inset-0 z-[85] flex items-end justify-center modal-backdrop p-2  sm:items-center sm:p-5"
        @click.self="confirmApplyOpen = false"
      >
        <div class="modal-surface w-full max-w-md rounded-[24px] p-5 space-y-4 text-xs sm:rounded-[28px]">
          <div class="flex items-center justify-between">
            <h4 class="text-sm font-semibold text-[hsl(var(--foreground))]">确认执行库内重整</h4>
            <button type="button" class="rounded p-1 hover:bg-[hsl(var(--accent))]" @click="confirmApplyOpen = false">
              <X class="h-4 w-4" />
            </button>
          </div>
          <p class="leading-relaxed text-[hsl(var(--muted-foreground))]">
            即将对根目录 <code class="font-mono text-[hsl(var(--foreground))]">{{ previewResult?.root }}</code> 执行以下操作：
          </p>
          <div class="rounded-xl bg-[hsl(var(--muted)/0.45)] p-3 font-medium text-[hsl(var(--foreground))]">
            移动 {{ selectedBreakdown.move }} / 合并 {{ selectedBreakdown.merge }} / 仅改名 {{ selectedBreakdown.renameOnly }}
            <span v-if="selectedBreakdown.scrapeOnly > 0"> / 仅重刮削 {{ selectedBreakdown.scrapeOnly }}</span>
            / 跳过冲突 {{ selectedBreakdown.skippedConflict }}
            <div v-if="form.do_scrape" class="mt-1 text-[11px] font-normal text-violet-600 dark:text-violet-400">
              执行完成后将对所选 {{ selectedItems.length }} 项触发定向重刮削（{{ form.scrape_overwrite ? '覆盖已有 NFO/海报' : '仅补缺' }}）
            </div>
          </div>
          <div
            v-if="hasRiskySelected"
            class="rounded-xl border border-amber-500/40 bg-amber-500/10 p-3 text-amber-700 dark:text-amber-300 space-y-2"
          >
            <div>
              您手动勾选了 {{ selectedBreakdown.conflict }} 条「冲突」项与 {{ selectedBreakdown.needsConfirm }} 条「待确认」项，请确认已逐条核对目标路径无误：
            </div>
            <label class="inline-flex cursor-pointer items-center gap-1.5 font-medium">
              <input v-model="riskyDoubleConfirmed" type="checkbox" class="rounded" />
              我已人工核对冲突/待确认项并确认执行
            </label>
          </div>
          <div class="flex justify-end gap-2">
            <Button size="sm" variant="outline" @click="confirmApplyOpen = false">取消</Button>
            <Button
              size="sm"
              :disabled="hasRiskySelected && !riskyDoubleConfirmed"
              @click="confirmExecuteApply"
            >
              确认执行（{{ selectedItems.length }} 项）
            </Button>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- 回滚二次确认弹窗 -->
    <Teleport to="body">
      <div
        v-if="rollbackTarget"
        class="fixed inset-0 z-[85] flex items-end justify-center modal-backdrop p-2  sm:items-center sm:p-5"
        @click.self="rollbackTarget = null"
      >
        <div class="modal-surface w-full max-w-md rounded-[24px] p-5 space-y-4 text-xs sm:rounded-[28px]">
          <div class="flex items-center justify-between">
            <h4 class="text-sm font-semibold text-[hsl(var(--foreground))]">确认回滚批次 #{{ rollbackTarget.batch_id }}</h4>
            <button type="button" class="rounded p-1 hover:bg-[hsl(var(--accent))]" @click="rollbackTarget = null">
              <X class="h-4 w-4" />
            </button>
          </div>
          <p class="leading-relaxed text-[hsl(var(--muted-foreground))]">
            回滚会把文件移回原路径，不改文件内容，并在完成后自动重新同步 STRM。确定继续吗？
          </p>
          <div class="flex justify-end gap-2">
            <Button size="sm" variant="outline" @click="rollbackTarget = null">取消</Button>
            <Button size="sm" variant="destructive" @click="confirmRollback">确认回滚</Button>
          </div>
        </div>
      </div>
    </Teleport>
    </div>
  </div>
</template>
