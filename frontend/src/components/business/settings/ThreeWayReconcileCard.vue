<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  GitCompareArrows,
  RefreshCw,
  FolderPlus,
  Trash2,
  Tv,
  CheckCircle2,
  AlertTriangle,
  Download,
  HardDrive,
  ChevronLeft,
  ChevronRight,
  ShieldCheck,
  Wrench,
} from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { Tooltip } from '@/components/ui/tooltip'
import {
  downloadThreeWayReconcileExport,
  fetchThreeWayReconcile,
  fetchThreeWayReconcileJob,
  repairThreeWayReconcile,
  runStrmHealthCheck,
  startThreeWayDriveScan,
  type StrmHealthCheckResult,
  type ThreeWayReconcileResult,
} from '@/api/opsCenter'
import { fetchDriveAccounts } from '@/api/extensions'
import type { DriveAccountItem } from '@/types/extensions'
import { getDriveTypeLabel } from '@/utils/driveType'
import ReconcileLimitBanner from './ReconcileLimitBanner.vue'
import { useToast } from '@/composables/useToast'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { useAuthStore } from '@/stores/auth'
import { TASK_WRITE } from '@/constants/permissions'
import { formatTime } from '@/lib/monitorOrganize'
import { formatBytes } from '@/lib/capacity'
import { extractErrorMessage } from '@/lib/driveAuth'

const props = withDefaults(
  defineProps<{
    embedded?: boolean
  }>(),
  { embedded: false },
)

const { toast } = useToast()
const { confirm: confirmDialog } = useConfirmDialog()
const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))

const loading = ref(false)
const scanningDrive = ref(false)
const includeDriveScan = ref(false)
const selectedAccountId = ref<number | null>(null)
const driveAccounts = ref<DriveAccountItem[]>([])
const budgetLimitHint = ref('')
const limitRootDir = ref('')
const activeJobId = ref<string | null>(null)
const jobStatusText = ref('')
const exporting = ref(false)
const repairingAction = ref<string | null>(null)
const data = ref<ThreeWayReconcileResult | null>(null)
const healthChecking = ref(false)
const healthHealing = ref(false)
const healthResult = ref<StrmHealthCheckResult | null>(null)
const scopeUnconfirmed = computed(() => selectedAccountId.value != null
  && healthResult.value?.account_id !== selectedAccountId.value)

type DiffTabKey = 'drive_missing' | 'drive_extra' | 'size_mismatch' | 'missing_strm' | 'orphan_strm'
const activeDiffTab = ref<DiffTabKey>('missing_strm')
const page = ref(1)
const PAGE_SIZE = 50

let pollTimer: ReturnType<typeof setTimeout> | null = null
let pollAbort: AbortController | null = null
let loadAbort: AbortController | null = null
let loadSeq = 0
let disposed = false

function isAbortError(err: unknown): boolean {
  const e = err as { code?: string; name?: string } | null | undefined
  return Boolean(e && (e.code === 'ERR_CANCELED' || e.name === 'CanceledError' || e.name === 'AbortError'))
}

function stopPoll() {
  if (pollTimer) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
  if (pollAbort) {
    pollAbort.abort()
    pollAbort = null
  }
}

onBeforeUnmount(() => {
  disposed = true
  stopPoll()
  if (loadAbort) {
    loadAbort.abort()
    loadAbort = null
  }
})

async function pollJob(jobId: string) {
  stopPoll()
  if (disposed) return
  const ctrl = new AbortController()
  pollAbort = ctrl
  try {
    const state = await fetchThreeWayReconcileJob(jobId, ctrl.signal)
    if (disposed) return
    if ((state.status === 'completed' || state.status === 'partial') && state.report) {
      data.value = state.report
      scanningDrive.value = false
      jobStatusText.value = ''
      if (state.status === 'partial' || state.report.ok === false) {
        toast.info('含网盘实时扫描的三方对账已完成（部分告警）', {
          description: state.report.warnings?.[0] || state.message || '部分账号已跳过或存在告警，请查看下方详情',
        })
      } else {
        toast.success('含网盘实时扫描的三方对账已完成')
      }
      return
    }
    if (state.status === 'partial') {
      scanningDrive.value = false
      jobStatusText.value = ''
      toast.info(state.message || '网盘实时对账部分完成，未生成完整报告')
      return
    }
    if (state.status === 'failed') {
      scanningDrive.value = false
      jobStatusText.value = ''
      toast.error(state.error || '网盘实时对账失败')
      return
    }
    jobStatusText.value = state.status === 'running' ? '正在扫描网盘目录（只读不删）...' : '排队中...'
    pollTimer = setTimeout(() => void pollJob(jobId), 2000)
  } catch (e: unknown) {
    if (disposed || isAbortError(e)) return
    scanningDrive.value = false
    jobStatusText.value = ''
    toast.error(extractErrorMessage(e, '轮询对账任务状态失败'))
  } finally {
    if (pollAbort === ctrl) pollAbort = null
  }
}

async function loadReconcile() {
  stopPoll()
  if (loadAbort) {
    loadAbort.abort()
    loadAbort = null
  }
  const seq = ++loadSeq
  const ctrl = new AbortController()
  loadAbort = ctrl
  page.value = 1
  limitRootDir.value = ''
  budgetLimitHint.value = ''
  if (includeDriveScan.value) {
    scanningDrive.value = true
    jobStatusText.value = '正在提交后台网盘扫描任务...'
    try {
      const queued = await startThreeWayDriveScan(500, ctrl.signal)
      if (disposed || seq !== loadSeq) return
      activeJobId.value = queued.job_id
      toast.info('已启动后台三方对账（含网盘实时扫描）')
      void pollJob(queued.job_id)
    } catch (e: unknown) {
      if (disposed || seq !== loadSeq || isAbortError(e)) return
      scanningDrive.value = false
      jobStatusText.value = ''
      toast.error(extractErrorMessage(e, '启动含网盘扫描的三方对账失败'))
    } finally {
      if (loadAbort === ctrl) loadAbort = null
    }
    return
  }

  scanningDrive.value = false
  jobStatusText.value = ''
  loading.value = true
  activeJobId.value = null
  try {
    const accountId = selectedAccountId.value
    const res = await fetchThreeWayReconcile(500, ctrl.signal, accountId, true)
    if (disposed || seq !== loadSeq) return
    if (res.limit_exceeded === true) {
      limitRootDir.value = res.strm_root_dir
      budgetLimitHint.value = res.message || '请按单个网盘账号分批核对'
      data.value = null
      return
    }
    data.value = res
  } catch (e: unknown) {
    if (disposed || seq !== loadSeq || isAbortError(e)) return
    const errCode = String((e as any)?.response?.data?.code || (e as any)?.code || '')
    const msg = extractErrorMessage(e, '获取三方差集对账失败')
    if (errCode === 'LIBRARY_REPAIR_LIMIT_EXCEEDED') {
      budgetLimitHint.value = msg
      data.value = null
      toast.info('当前媒体库缓存规模较大，请选择单个网盘账号分批核对缺漏')
    } else {
      toast.error(msg)
    }
  } finally {
    if (loadAbort === ctrl) loadAbort = null
    if (seq === loadSeq) loading.value = false
  }
}

function selectAccountAndLoad(accId: number | null) {
  if (accId !== selectedAccountId.value) healthResult.value = null
  selectedAccountId.value = accId
  includeDriveScan.value = false
  void loadReconcile()
}

async function handleExportCsv() {
  exporting.value = true
  try {
    const blob = await downloadThreeWayReconcileExport({
      format: 'csv',
      account_id: selectedAccountId.value,
      include_drive_scan: includeDriveScan.value || Boolean(data.value?.drive_scan?.enabled),
      job_id: activeJobId.value,
    })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `reconcile-report-${new Date().toISOString().slice(0, 10)}.csv`
    document.body.appendChild(a)
    a.click()
    a.remove()
    URL.revokeObjectURL(url)
    toast.success('已导出对账表格')
  } catch (e: unknown) {
    toast.error(extractErrorMessage(e, '导出对账表格失败'))
  } finally {
    exporting.value = false
  }
}

async function handleHealthCheck(autoHeal = false) {
  if (healthChecking.value || healthHealing.value) return
  const accountId = selectedAccountId.value
  if (autoHeal) {
    if (scopeUnconfirmed.value) return
    const ok = await confirmDialog({
      title: '确认重建修复异常 .strm',
      description: `检测到 ${healthResult.value?.broken ?? 0} 个异常 .strm（空文件/非法链接/缓存已缺失），将按当前本地网盘缓存重新生成覆盖修复，不触碰 .trash/ 回收区与外部工具文件。`,
      confirmText: '开始重建修复',
    })
    if (!ok || accountId !== selectedAccountId.value) return
    healthHealing.value = true
  } else {
    healthChecking.value = true
  }
  try {
    const res = await runStrmHealthCheck({
      auto_heal: autoHeal, limit: 500,
      ...(accountId != null ? { account_id: accountId } : {}),
    })
    if (accountId !== selectedAccountId.value) return
    healthResult.value = res
    if (scopeUnconfirmed.value) {
      toast.info('检查结果可能包含其他账号，请核对下方记录')
    } else if (res.broken === 0) {
      toast.success('坏链检查通过', { description: res.message })
    } else if (autoHeal && res.healed) {
      toast.success('已完成重建修复', { description: res.message })
      await loadReconcile()
    } else {
      toast.info(res.message || `检查发现 ${res.broken} 个异常 .strm`)
    }
  } catch (e: unknown) {
    if (accountId !== selectedAccountId.value) return
    toast.error(extractErrorMessage(e, autoHeal ? '重建修复失败' : '检查坏链失败'))
  } finally {
    healthChecking.value = false
    healthHealing.value = false
  }
}

async function handleRepair(action: 'generate_missing_strm' | 'trash_orphans' | 'refresh_targets') {
  if (action === 'trash_orphans') {
    const orphanCount = data.value?.summary?.orphan_strm_count ?? 0
    const ok = await confirmDialog({
      title: '确认将孤儿 .strm 移入回收站 回收区',
      description: `共 ${orphanCount} 个本系统归属的孤儿 .strm 将安全移至 ${data.value?.strm_root_dir || '/strm'}/.trash/（可随时手工恢复，外部非 /dl2/ 文件自动跳过不触碰）。`,
      confirmText: `移入回收站 (${orphanCount})`,
      variant: 'destructive',
    })
    if (!ok) return
  }
  repairingAction.value = action
  try {
    const res = await repairThreeWayReconcile(action)
    if (res.ok) {
      toast.success('修复操作完成', { description: res.message })
    } else {
      toast.info(res.message || '未触发修复')
    }
    includeDriveScan.value = false
    await loadReconcile()
  } catch (e: unknown) {
    toast.error(extractErrorMessage(e, '执行修复失败'))
  } finally {
    repairingAction.value = null
  }
}

const showDriveScanCards = computed(() => Boolean(includeDriveScan.value || data.value?.drive_scan?.enabled))
const driveScanCompleted = computed(() => Boolean(data.value?.drive_scan?.enabled))

const visibleDiffCards = computed(() => {
  const s = data.value?.summary
  const localCards = [
    { key: 'missing_strm' as DiffTabKey, label: '缺 STRM', fullLabel: '缺 STRM（缓存有/磁盘无）', count: s?.missing_strm_count ?? 0, tone: 'text-sky-600 dark:text-sky-400', pending: false },
    { key: 'orphan_strm' as DiffTabKey, label: '孤儿 STRM', fullLabel: '孤儿 STRM（磁盘多余，仅统计本系统归属）', count: s?.orphan_strm_count ?? 0, tone: 'text-amber-600 dark:text-amber-400', pending: false },
  ]
  if (!showDriveScanCards.value) {
    return localCards
  }
  const drivePending = !driveScanCompleted.value
  return [
    { key: 'drive_missing' as DiffTabKey, label: '网盘缺失', fullLabel: '网盘缺失（缓存有/网盘无）', count: s?.drive_missing_count ?? 0, tone: 'text-rose-600 dark:text-rose-400', pending: drivePending },
    { key: 'drive_extra' as DiffTabKey, label: '网盘新增', fullLabel: '网盘新增（网盘有/缓存无）', count: s?.drive_extra_count ?? 0, tone: 'text-indigo-600 dark:text-indigo-400', pending: drivePending },
    { key: 'size_mismatch' as DiffTabKey, label: '大小不一致', fullLabel: '文件大小不一致', count: s?.size_mismatch_count ?? 0, tone: 'text-orange-600 dark:text-orange-400', pending: drivePending },
    ...localCards,
  ]
})

const activeCardPending = computed(() =>
  Boolean(visibleDiffCards.value.find((c) => c.key === activeDiffTab.value)?.pending),
)

watch(
  () => [showDriveScanCards.value, data.value?.summary?.missing_strm_count, data.value?.summary?.orphan_strm_count] as const,
  ([showFull, missCnt, orphCnt]) => {
    const allowedKeys = visibleDiffCards.value.map((c) => c.key)
    if (!allowedKeys.includes(activeDiffTab.value)) {
      activeDiffTab.value = (orphCnt ?? 0) > 0 && (missCnt ?? 0) === 0 ? 'orphan_strm' : 'missing_strm'
      page.value = 1
    } else if (!showFull && (missCnt ?? 0) === 0 && (orphCnt ?? 0) > 0 && activeDiffTab.value === 'missing_strm') {
      activeDiffTab.value = 'orphan_strm'
      page.value = 1
    }
  },
)

const currentRows = computed<Array<{ path: string; sizeDb?: number | null; sizeDrive?: number | null; detail: string }>>(() => {
  if (!data.value) return []
  switch (activeDiffTab.value) {
    case 'drive_missing':
      return (data.value.drive_missing || []).map((x) => ({
        path: x.path,
        sizeDb: x.size,
        sizeDrive: null,
        detail: `${x.account_name ? `[${x.account_name}] ` : ''}缓存存在但网盘未找到（只报告不删）`,
      }))
    case 'drive_extra':
      return (data.value.drive_extra || []).map((x) => ({
        path: x.path,
        sizeDb: null,
        sizeDrive: x.size,
        detail: `${x.account_name ? `[${x.account_name}] ` : ''}网盘存在但尚未入目录缓存`,
      }))
    case 'size_mismatch':
      return (data.value.size_mismatch || []).map((x) => ({
        path: x.path,
        sizeDb: x.db_size,
        sizeDrive: x.drive_size,
        detail: `${x.account_name ? `[${x.account_name}] ` : ''}差值 ${x.delta > 0 ? '+' : ''}${x.delta} B`,
      }))
    case 'missing_strm':
      return (data.value.missing_strm || []).map((p) => ({
        path: p,
        detail: '缓存应有但本地缺 .strm',
      }))
    case 'orphan_strm':
      return (data.value.orphan_strm || []).map((p) => ({
        path: p,
        detail: '本地多余孤儿 .strm',
      }))
  }
})

const totalPages = computed(() => Math.max(1, Math.ceil(currentRows.value.length / PAGE_SIZE)))
const pagedRows = computed(() => {
  const start = (page.value - 1) * PAGE_SIZE
  return currentRows.value.slice(start, start + PAGE_SIZE)
})

function switchDiffTab(key: DiffTabKey) {
  activeDiffTab.value = key
  page.value = 1
}

onMounted(() => {
  void fetchDriveAccounts()
    .then((rows) => {
      if (!disposed) {
        driveAccounts.value = (rows || []).filter((a) => a.enabled)
      }
    })
    .catch(() => {
      // ignore optional account scope list error
    })
  void loadReconcile()
})
</script>

<template>
  <div
    :class="
      props.embedded
        ? 'space-y-2.5'
        : 'rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 shadow-2xs space-y-3'
    "
  >
    <div v-if="!props.embedded" class="flex items-center gap-2.5">
      <span class="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-[hsl(var(--muted)/0.65)] text-[hsl(var(--foreground))]">
        <GitCompareArrows class="h-4 w-4" />
      </span>
      <div class="min-w-0">
        <div class="text-sm font-semibold text-[hsl(var(--foreground))]">网盘缓存 ↔ 本地 STRM ↔ 外部媒体库三方差集对账</div>
        <p class="text-[11px] text-[hsl(var(--muted-foreground))]">只读报告，绝不自动删文件；开启网盘实扫可核对实时差集</p>
      </div>
    </div>

    <div class="flex flex-wrap items-center justify-between gap-2 text-xs">
      <div class="text-[11px] text-[hsl(var(--muted-foreground))]">
        根目录：<span class="font-mono text-[hsl(var(--foreground))]">{{ data?.strm_root_dir || limitRootDir || '/strm' }}</span>
        <span v-if="data?.generated_at" class="ml-1.5">· {{ formatTime(data.generated_at) }}</span>
        <span v-if="data?.drive_scan?.enabled" class="ml-1.5 text-emerald-600 dark:text-emerald-400">
          · 已检查 {{ data.drive_scan.account_count }} 个账号、{{ data.drive_scan.scanned_files }} 个文件（{{ (data.drive_scan.duration_ms / 1000).toFixed(1) }} 秒）
        </span>
        <span v-if="data?.summary?.skipped_unmanaged_external" class="ml-1.5 text-[hsl(var(--muted-foreground))]">
          · 已保护外部未纳管 {{ data.summary.skipped_unmanaged_external }}
        </span>
      </div>
      <div class="flex flex-wrap items-center gap-1.5">
        <select
          v-if="driveAccounts.length > 0 && !includeDriveScan"
          :value="selectedAccountId ?? ''"
          class="h-7 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2 text-[11px] text-[hsl(var(--foreground))]"
          :disabled="loading || scanningDrive"
          title="全库缓存超过 5 万条时，可按单个网盘账号分批核对缺漏"
          @change="selectAccountAndLoad(($event.target as HTMLSelectElement).value ? Number(($event.target as HTMLSelectElement).value) : null)"
        >
          <option value="">全部账号</option>
          <option v-for="acc in driveAccounts" :key="acc.id" :value="acc.id">
            {{ acc.name }}（{{ getDriveTypeLabel(acc.drive_type) }}）
          </option>
        </select>
        <Tooltip text="开启后会直接连网盘拉取最新文件列表参与核对（耗时较长，只读不删）">
          <label class="inline-flex items-center gap-1.5 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/25 px-2 py-1 text-[11px] cursor-pointer">
            <HardDrive class="h-3 w-3 text-[hsl(var(--muted-foreground))]" />
            <span>含网盘实扫</span>
            <ToggleSwitch v-model="includeDriveScan" :disabled="scanningDrive" />
          </label>
        </Tooltip>
        <Tooltip text="对比网盘缓存、本地播放文件与 Emby 清单，找出漏生成或多余的文件（只查不改）">
          <Button size="sm" variant="outline" class="h-7 px-2.5 text-xs" :disabled="loading || scanningDrive" @click="loadReconcile">
            <RefreshCw class="mr-1 h-3 w-3" :class="loading || scanningDrive ? 'animate-spin' : ''" />
            {{ scanningDrive ? '扫描中...' : (includeDriveScan ? '联盘核对缺漏' : '核对缺漏') }}
          </Button>
        </Tooltip>
        <Tooltip text="抽查前 500 个本系统 .strm 里的播放网址，排查空文件、非法链接或已失效文件（只查不改，自动跳过回收区）">
          <Button
            size="sm"
            variant="outline"
            class="h-7 px-2.5 text-xs"
            :disabled="!canWrite || healthChecking || healthHealing"
            @click="handleHealthCheck(false)"
          >
            <ShieldCheck class="mr-1 h-3 w-3" :class="healthChecking ? 'animate-spin' : ''" />
            {{ healthChecking ? '检查中...' : '检查坏链' }}
          </Button>
        </Tooltip>
        <Tooltip text="将本次核对出的差异明细导出为表格文件，方便离线排查">
          <Button size="sm" variant="outline" class="h-7 px-2.5 text-xs" :disabled="exporting || loading || !data" @click="handleExportCsv">
            <Download class="mr-1 h-3 w-3" />
            导出表格
          </Button>
        </Tooltip>
      </div>
    </div>

    <!-- 坏链检查结果条（仅点击检查后显示，仅异常 > 0 时浮现重建修复） -->
    <div v-if="healthResult" class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.2)] p-2.5 space-y-1.5 text-xs">
      <p v-if="scopeUnconfirmed" class="text-amber-700 dark:text-amber-300">
        未能确认检查范围，结果可能包含其他账号。如需修复，请选择全部账号后重新检查。
      </p>
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex flex-wrap items-center gap-1.5">
          <span class="font-medium">坏链检查</span>
          <span class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10.5px] tabular-nums">已查 {{ healthResult.checked }}</span>
          <span class="rounded-full bg-emerald-500/15 px-2 py-0.5 text-[10.5px] text-emerald-600 dark:text-emerald-400 tabular-nums">正常 {{ healthResult.healthy }}</span>
          <span
            class="rounded-full px-2 py-0.5 text-[10.5px] tabular-nums"
            :class="healthResult.broken > 0 ? 'bg-rose-500/15 text-rose-600 dark:text-rose-400' : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'"
          >
            异常 {{ healthResult.broken }}
          </span>
          <span class="text-[11px] text-[hsl(var(--muted-foreground))]">{{ healthResult.message }}</span>
        </div>
        <div class="flex items-center gap-2">
          <Tooltip
            v-if="healthResult.broken > 0 && canWrite && !scopeUnconfirmed"
            text="按当前本地网盘缓存重新生成并覆盖修复异常 .strm（不触碰 .trash/ 回收区与外部工具文件）"
          >
            <Button
              size="sm"
              class="h-6 px-2.5 text-[11px]"
              :disabled="healthHealing || healthChecking"
              @click="handleHealthCheck(true)"
            >
              <Wrench class="mr-1 h-3 w-3" />
              {{ healthHealing ? '修复中...' : '重建修复' }}
            </Button>
          </Tooltip>
          <button
            type="button"
            class="text-[11px] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
            @click="healthResult = null"
          >
            收起
          </button>
        </div>
      </div>
      <div v-if="healthResult.broken_items?.length" class="max-h-32 overflow-auto rounded-lg border border-rose-500/30 bg-rose-500/5 px-2.5 py-1.5 space-y-1">
        <div v-for="bi in healthResult.broken_items" :key="bi.rel_path" class="flex justify-between gap-2 text-[11px]">
          <span class="truncate font-mono">{{ bi.rel_path }}</span>
          <span class="shrink-0 text-rose-500">{{ bi.reason }}</span>
        </div>
      </div>
    </div>

    <ReconcileLimitBanner
      v-if="budgetLimitHint"
      :budget-limit-hint="budgetLimitHint"
      :drive-accounts="driveAccounts"
      @select="selectAccountAndLoad"
    />

    <div v-if="data?.scoped_account_name" class="rounded-lg border border-sky-500/30 bg-sky-500/8 px-2.5 py-1.5 text-[11px] text-sky-700 dark:text-sky-300">
      可导出当前账号的报告，批量修复需选择全部账号。当前核对：<strong>{{ data.scoped_account_name }}</strong>
      <span v-if="data.scoped_orphan_checked === false" class="ml-1 opacity-85">（共用目录时只检查遗漏和更新延迟）</span>
    </div>

    <div v-if="scanningDrive" class="rounded-lg border border-sky-500/30 bg-sky-500/10 px-2.5 py-1.5 text-[11px] text-sky-700 dark:text-sky-300">
      {{ jobStatusText || '后台正在执行只读网盘扫描...' }}
    </div>

    <div v-if="data?.warnings?.length" class="rounded-lg border border-rose-500/35 bg-rose-500/10 px-2.5 py-1.5 text-[11px] text-rose-700 dark:text-rose-300">
      <div class="font-semibold">对账告警：</div>
      <div v-for="(w, idx) in data.warnings" :key="idx">· {{ w }}</div>
    </div>

    <div v-if="data?.drive_scan?.skipped_accounts?.length" class="rounded-lg border border-amber-500/30 bg-amber-500/10 px-2.5 py-1.5 text-[11px] text-amber-700 dark:text-amber-300">
      已跳过：
      <span v-for="(sk, idx) in data.drive_scan.skipped_accounts" :key="idx" class="mr-2 font-mono">
        {{ sk.account_name }}({{ sk.reason }})
      </span>
    </div>

    <div v-if="data" class="space-y-2.5">
      <!-- 差集胶囊行（未开网盘实扫仅展示 2 张核心卡，开启后展开完整 5 张卡） -->
      <div
        class="grid gap-1.5"
        :class="showDriveScanCards ? 'grid-cols-2 sm:grid-cols-5' : 'grid-cols-2'"
      >
        <button
          v-for="card in visibleDiffCards"
          :key="card.key"
          type="button"
          class="flex items-center justify-between gap-2 rounded-lg border px-2.5 py-1.5 text-left transition cursor-pointer"
          :class="
            activeDiffTab === card.key
              ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary))]/8'
              : 'border-[hsl(var(--border))] bg-[hsl(var(--background)/0.6)] hover:bg-[hsl(var(--muted))]/35'
          "
          :title="card.fullLabel"
          @click="switchDiffTab(card.key)"
        >
          <span class="truncate text-[11px] text-[hsl(var(--muted-foreground))]">{{ card.label }}</span>
          <span
            class="text-sm font-bold tabular-nums shrink-0"
            :class="card.pending ? 'text-[hsl(var(--muted-foreground))]' : (card.count > 0 ? card.tone : 'text-emerald-600 dark:text-emerald-400')"
          >
            {{ card.pending ? '—' : card.count }}
          </span>
        </button>
      </div>

      <!-- 差集明细（无差异时仅占单行，不撑大空白框） -->
      <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/18 px-2.5 py-2 space-y-2 text-xs">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex items-center gap-1.5 text-[11px]">
            <CheckCircle2 v-if="!pagedRows.length && !activeCardPending" class="h-3.5 w-3.5 text-emerald-600 dark:text-emerald-400 shrink-0" />
            <span class="font-medium text-[hsl(var(--foreground))]">
              {{ visibleDiffCards.find((c) => c.key === activeDiffTab)?.fullLabel }}（{{ activeCardPending ? '待实扫' : currentRows.length }}）
            </span>
            <span
              v-if="!pagedRows.length"
              class="text-[hsl(var(--muted-foreground))]"
            >
              — {{ activeCardPending ? '请点击「联盘核对缺漏」开始核对' : '无差异' }}
            </span>
          </div>
          <div class="flex items-center gap-1.5">
            <Button
              v-if="activeDiffTab === 'missing_strm' && data.summary.missing_strm_count > 0"
              size="sm"
              variant="outline"
              class="h-6 px-2 text-[11px]"
              :disabled="!canWrite || !!data?.scoped_account_id || Boolean(repairingAction) || loading"
              @click="handleRepair('generate_missing_strm')"
            >
              <FolderPlus class="mr-1 h-3 w-3" />
              {{ repairingAction === 'generate_missing_strm' ? '补生成中...' : '一键补生成' }}
            </Button>
            <Button
              v-if="activeDiffTab === 'orphan_strm' && data.summary.orphan_strm_count > 0"
              size="sm"
              variant="outline"
              class="h-6 px-2 text-[11px]"
              :disabled="!canWrite || !!data?.scoped_account_id || Boolean(repairingAction) || loading"
              @click="handleRepair('trash_orphans')"
            >
              <Trash2 class="mr-1 h-3 w-3" />
              {{ repairingAction === 'trash_orphans' ? '移入中...' : '移入回收站' }}
            </Button>
          </div>
        </div>

        <div v-if="pagedRows.length" class="max-h-56 overflow-auto rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--card))]">
          <table class="w-full min-w-[640px] text-left text-[11px]">
            <thead class="sticky top-0 bg-[hsl(var(--muted))]/80 text-[hsl(var(--muted-foreground))]">
              <tr>
                <th class="px-2.5 py-1.5">路径</th>
                <th class="px-2.5 py-1.5 whitespace-nowrap">缓存 / 网盘大小</th>
                <th class="px-2.5 py-1.5">说明</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(r, i) in pagedRows" :key="`${r.path}-${i}`" class="border-t border-[hsl(var(--border))]">
                <td class="max-w-[360px] truncate px-2.5 py-1 font-mono" :title="r.path">{{ r.path }}</td>
                <td class="px-2.5 py-1 whitespace-nowrap font-mono text-[10.5px]">
                  {{ r.sizeDb != null ? formatBytes(r.sizeDb) : '—' }} / {{ r.sizeDrive != null ? formatBytes(r.sizeDrive) : '—' }}
                </td>
                <td class="px-2.5 py-1 text-[hsl(var(--muted-foreground))]">{{ r.detail }}</td>
              </tr>
            </tbody>
          </table>
        </div>

        <div v-if="totalPages > 1" class="flex items-center justify-end gap-1.5 text-[11px]">
          <Button size="sm" variant="outline" class="h-6 w-6 p-0" :disabled="page <= 1" @click="page -= 1">
            <ChevronLeft class="h-3 w-3" />
          </Button>
          <span>{{ page }} / {{ totalPages }}</span>
          <Button size="sm" variant="outline" class="h-6 w-6 p-0" :disabled="page >= totalPages" @click="page += 1">
            <ChevronRight class="h-3 w-3" />
          </Button>
        </div>
      </div>

      <!-- 外部媒体库水位：单行紧凑排布 -->
      <div class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/18 px-2.5 py-1.5 text-[11px]">
        <div class="flex flex-wrap items-center gap-2 min-w-0">
          <span class="font-medium text-violet-600 dark:text-violet-400 shrink-0">
            媒体库水位（已对齐 {{ data.summary.synced_count }}/{{ data.summary.drive_cache_count }}）
          </span>
          <span v-if="!data.targets.length" class="inline-flex items-center gap-1 text-[hsl(var(--muted-foreground))]">
            <AlertTriangle class="h-3 w-3 text-amber-500" />
            未启用外部媒体库
          </span>
          <span
            v-for="t in data.targets"
            :key="t.id"
            class="inline-flex items-center gap-1.5 rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-2 py-0.5"
            :title="`上次刷新：${t.last_refreshed_at ? formatTime(t.last_refreshed_at) : '从未刷新'}`"
          >
            <span class="font-medium text-[hsl(var(--foreground))]">{{ t.name }}</span>
            <span class="text-[10px] text-[hsl(var(--muted-foreground))]">{{ t.kind === 'emby' ? 'Emby 媒体库' : t.kind === 'jellyfin' ? 'Jellyfin 媒体库' : '媒体库' }}</span>
            <span
              class="rounded-full px-1.5 py-0 text-[10px] font-semibold"
              :class="t.pending_count > 0 ? 'bg-amber-500/15 text-amber-600 dark:text-amber-300' : 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400'"
            >
              {{ t.pending_count > 0 ? `待刷 ${t.pending_count}` : '已同步' }}
            </span>
          </span>
        </div>
        <Button
          v-if="data.targets.length > 0"
          size="sm"
          variant="outline"
          class="h-6 px-2 text-[11px] shrink-0"
          :disabled="!canWrite || !!data?.scoped_account_id || Boolean(repairingAction) || loading"
          @click="handleRepair('refresh_targets')"
        >
          <Tv class="mr-1 h-3 w-3" />
          {{ repairingAction === 'refresh_targets' ? '刷新中...' : '全部刷新' }}
        </Button>
      </div>
    </div>
  </div>
</template>
