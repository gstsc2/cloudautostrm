<script setup lang="ts">
import BaseModal from '@/components/ui/BaseModal.vue'
import { computed, defineAsyncComponent, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { actionLabel, logTargetText, moduleLabelFor, selfcheckText } from '@/lib/operationLogLabels'
import { copyToClipboard } from '@/lib/clipboard'
import { useRoute, useRouter } from 'vue-router'
import {
  Activity,
  AlertTriangle,
  Archive,
  Bell,
  CalendarClock,
  CheckCircle2,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  Copy,
  Database,
  Download,
  FileCode2,
  FolderSync,
  HardDrive,
  Loader2,
  PauseCircle,
  PlayCircle,
  RefreshCw,
  RotateCcw,
  ScrollText,
  ShieldCheck,
  Stethoscope,
  Trash2,
  Upload,
  X,
  XCircle,
} from 'lucide-vue-next'

import {
  ackOperationLogs,
  createBackupSnapshot,
  deleteBackupSnapshot,
  downloadBackupSnapshotBlob,
  exportDeclarativeConfig,
  fetchAuthSessions,
  fetchBackupList,
  fetchHealthProbes,
  fetchOperationLogDetail,
  fetchOperationLogs,
  fetchOperationLogsSummary,
  fetchPrometheusMetricsText,
  fetchQuotaStatus,
  fetchRunningOperations,
  fetchSecurityStatus,
  importDeclarativeConfig,
  pauseSchedulerGlobal,
  purgeOperationLogs,
  restoreBackupSnapshot,
  resumeSchedulerGlobal,
  revokeAuthSession,
  revokeOtherAuthSessions,
  uploadBackupSnapshotZip,
  type AuthSessionItem,
  type BackupRestoreMode,
  type BackupRestoreResult,
  type BackupSnapshotItem,
  type HealthProbeItem,
  type OperationLogDetail,
  type OperationLogItem,
  type OperationLogModuleOption,
  type OperationLogSummaryResult,
  type QuotaRuntimeStatus,
  type RunningOperationItem,
  type SecurityStatusResult,
} from '@/api/opsCenter'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import PageHeader from '@/components/ui/page-header/PageHeader.vue'
import PageFrame from '@/components/ui/page-frame/PageFrame.vue'
import SettingsSubRail, { type SettingsSubRailItem } from '@/components/business/settings/SettingsSubRail.vue'
import { SettingCard } from '@/components/ui/setting-card'
const SelfcheckCard = defineAsyncComponent(() => import('@/components/business/ops/SelfcheckCard.vue'))
const BackupScheduleCard = defineAsyncComponent(() => import('@/components/business/ops/BackupScheduleCard.vue'))
const SchedulerCalendarSection = defineAsyncComponent(() => import('@/components/business/ops/SchedulerCalendarSection.vue'))
const AuditLogSection = defineAsyncComponent(() => import('@/components/business/settings/AuditLogSection.vue'))
const RuntimeMemoryProfileCard = defineAsyncComponent(() => import('@/components/business/settings/system/RuntimeMemoryProfileCard.vue'))
const CacheSection = defineAsyncComponent(() => import('@/components/business/settings/CacheSection.vue'))
const CredentialsHealthCard = defineAsyncComponent(() => import('@/components/business/settings/CredentialsHealthCard.vue'))
const Dl302Section = defineAsyncComponent(() => import('@/components/business/settings/Dl302Section.vue'))
const DiagnosticsSection = defineAsyncComponent(() => import('@/components/business/settings/system/DiagnosticsSection.vue'))
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { useToast } from '@/composables/useToast'
import { AUDIT_READ, TASK_WRITE, USER_WRITE } from '@/constants/permissions'
import { formatBytes } from '@/lib/capacity'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatTime } from '@/lib/monitorOrganize'
import { useAuthStore } from '@/stores/auth'

const auth = useAuthStore()
const route = useRoute()
const router = useRouter()
const { toast } = useToast()
const { confirm: confirmDialog } = useConfirmDialog()
const canReadAudit = computed(() => auth.permissions.includes(AUDIT_READ))
const canWriteTask = computed(() => auth.permissions.includes(TASK_WRITE))
const canWriteUser = computed(() => auth.permissions.includes(USER_WRITE))

type OpsTab = 'logs' | 'audit' | 'playback' | 'scheduler' | 'probes' | 'diagnostics' | 'backup' | 'cache'
const activeTab = ref<OpsTab>('logs')
const prometheusExpanded = ref(false)

const AUDIT_ONLY_TABS = new Set<OpsTab>(['audit', 'diagnostics', 'backup'])
const ALL_TABS: SettingsSubRailItem[] = [
  { key: 'logs', label: '运行日志', description: '各模块执行记录与进行中任务', icon: ScrollText },
  { key: 'audit', label: '审计日志', description: '用户登录与敏感操作审计', icon: ShieldCheck },
  { key: 'playback', label: '播放记录', description: '播放统计、播放会话日志与播放质量', icon: PlayCircle },
  { key: 'scheduler', label: '调度管理', description: '全局自动调度总闸与 24h 定时日历', icon: CalendarClock },
  { key: 'probes', label: '自检与探针', description: '系统自检与依赖连通性探测', icon: Activity },
  { key: 'diagnostics', label: '诊断与运行状态', description: '后台任务、接口状态与诊断包', icon: Stethoscope },
  { key: 'backup', label: '备份与安全', description: '凭据健康、快照备份与登录会话', icon: Archive },
  { key: 'cache', label: '缓存与维护', description: '内存档位、缓存清理与库维护', icon: Database },
]
const visibleTabs = computed(() =>
  ALL_TABS.filter((t) => !AUDIT_ONLY_TABS.has(t.key as OpsTab) || canReadAudit.value),
)

// ---------------- Tab 1: Operation Logs ----------------
const logsLoading = ref(false)
const logsList = ref<OperationLogItem[]>([])
const logsTotal = ref(0)
const logsModules = ref<string[]>([])
const logsModuleOptions = ref<OperationLogModuleOption[]>([])
const logsSummary = ref<(OperationLogSummaryResult & { scope_detail?: string }) | null>(null)
const selectedLogDetail = ref<OperationLogDetail | null>(null)
const detailDrawerOpen = ref(false)
const detailLoading = ref(false)
const activeLogId = ref<number | null>(null)
const runningItems = ref<RunningOperationItem[]>([])
const runningCount = ref(0)
const runningAsOf = ref<string | null>(null)
let runningPollTimer: ReturnType<typeof setInterval> | null = null
let runningPollInFlight = false
let runningPollAbort: AbortController | null = null
let pageDisposed = false
const logFilters = reactive({
  module: '',
  action: '',
  status: '',
  target_id: '',
  q: '',
  hours: null as number | null,
  page: 1,
  pageSize: 25,
})

const isRunningView = computed(() => logFilters.status === 'running')

const filteredRunningItems = computed(() => {
  const mod = logFilters.module.trim()
  const q = logFilters.q.trim().toLowerCase()
  return runningItems.value.filter((it) => {
    if (mod && it.module !== mod) return false
    if (q) {
      const hay = `${it.name} ${it.module_label} ${it.action} ${it.stage}`.toLowerCase()
      if (!hay.includes(q)) return false
    }
    return true
  })
})

function formatRunningProgressText(item: RunningOperationItem): string {
  const p = item.progress
  if (p && typeof p === 'object') {
    const msg = String(p.message || '').trim()
    const done = Number(p.done ?? 0)
    const total = Number(p.total ?? 0)
    if (msg) return selfcheckText(msg)
    if (total > 0) return `${done}/${total}`
    return selfcheckText(item.progress_text)
  }
  return selfcheckText(String(p || item.progress_text || '').trim())
}

function getRunningProgressPercent(item: RunningOperationItem): number | null {
  const p = item.progress
  if (!p || typeof p !== 'object') return null
  const total = Number(p.total ?? 0)
  if (!Number.isFinite(total) || total <= 0) return null
  const done = Math.max(0, Math.min(total, Number(p.done ?? 0)))
  return Math.round((done / total) * 100)
}

function formatDurationMs(ms: number) {
  const v = Math.max(0, Number(ms) || 0)
  if (v < 1000) return `${v} 毫秒`
  const sec = v / 1000
  if (sec < 60) return `${sec.toFixed(1)} 秒`
  const min = Math.floor(sec / 60)
  const rem = Math.round(sec % 60)
  return `${min} 分 ${rem} 秒`
}

function statusLabel(st: string) {
  const key = String(st || '').trim().toLowerCase()
  if (key === 'success' || key === 'ok' || key === 'completed' || key === 'done') return '成功'
  if (key === 'failed' || key === 'error' || key === 'fail') return '失败'
  if (key === 'partial') return '部分成功'
  if (key === 'skipped') return '跳过'
  if (key === 'stopped') return '停止'
  if (key === 'running') return '进行中'
  if (key === 'pending') return '等待中'
  if (key === 'queued') return '排队中'
  if (key === 'cancelled' || key === 'canceled') return '已取消'
  if (key === 'timeout') return '超时'
  if (key === 'warn' || key === 'warning') return '告警'
  if (key === 'healthy') return '健康'
  if (key === 'degraded') return '降级'
  if (key === 'unhealthy') return '异常'
  return '其他状态'
}

const RUNNING_SOURCE_LABELS: Record<string, string> = {
  heartbeat: '实时任务监控',
  monitor_organize_runs: '监控整理',
  library_repair: '库内重整',
  apscheduler: '定时调度器',
  scheduler: '定时调度',
  workflow: '工作流',
  manual: '手动触发',
  system: '系统内部',
  webhook: '外部回调',
  api: '接口调用',
}

function runningSourceLabel(source: string) {
  const raw = String(source || '').trim()
  if (!raw) return '-'
  return RUNNING_SOURCE_LABELS[raw.toLowerCase()] || '其他来源'
}

function logEntryLevelLabel(level: string) {
  const lv = String(level || '').trim().toLowerCase()
  if (lv === 'info') return '信息'
  if (lv === 'warn' || lv === 'warning') return '告警'
  if (lv === 'error') return '错误'
  if (lv === 'fatal' || lv === 'critical') return '严重'
  if (lv === 'debug') return '调试'
  if (lv === 'success') return '成功'
  return '信息'
}

const dynamicModuleLabelMap = computed(() => new Map(
  logsModuleOptions.value.map(({ code, label }) => [code, moduleLabelFor(code, label)]),
))

function moduleLabel(code: string) {
  return dynamicModuleLabelMap.value.get(code) || moduleLabelFor(code)
}

const moduleSelectOptions = computed<OperationLogModuleOption[]>(() => {
  const codes = logsModuleOptions.value.length ? logsModuleOptions.value.map(opt => opt.code) : logsModules.value
  return codes.map(code => ({ code, label: moduleLabel(code) }))
})

function statusBadgeClass(st: string) {
  if (st === 'success') return 'bg-emerald-500/15 text-emerald-500 border-emerald-500/30'
  if (st === 'failed' || st === 'error') return 'bg-rose-500/15 text-rose-500 border-rose-500/30'
  if (st === 'partial') return 'bg-sky-500/15 text-sky-500 border-sky-500/30'
  if (st === 'running') return 'bg-indigo-500/15 text-indigo-500 border-indigo-500/30'
  if (st === 'stopped' || st === 'skipped') return 'bg-amber-500/15 text-amber-500 border-amber-500/30'
  return 'bg-[hsl(var(--primary)/0.12)] text-[hsl(var(--primary))] border-[hsl(var(--primary)/0.3)]'
}

function stopRunningPoll() {
  if (runningPollTimer !== null) {
    clearInterval(runningPollTimer)
    runningPollTimer = null
  }
  if (runningPollAbort) {
    runningPollAbort.abort()
    runningPollAbort = null
  }
  runningPollInFlight = false
}

function syncRunningPoll() {
  stopRunningPoll()
  if (pageDisposed) return
  if (activeTab.value === 'logs' && logFilters.status === 'running') {
    runningPollTimer = setInterval(() => {
      void loadRunningOnly()
    }, 5000)
  }
}

async function loadRunningOnly() {
  if (pageDisposed || runningPollInFlight) return
  runningPollInFlight = true
  const controller = new AbortController()
  runningPollAbort = controller
  try {
    const runRes = await fetchRunningOperations(controller.signal)
    if (pageDisposed || controller.signal.aborted) return
    runningItems.value = runRes.items || []
    runningCount.value = Number(runRes.running_count || 0)
    runningAsOf.value = runRes.as_of || null
  } catch {
    // 轮询静默忽略瞬时网络波动或取消
  } finally {
    if (runningPollAbort === controller) {
      runningPollAbort = null
    }
    runningPollInFlight = false
  }
}

async function loadLogs(manual = false) {
  logsLoading.value = true
  try {
    if (logFilters.status === 'running') {
      const [runRes, sumRes] = await Promise.all([
        fetchRunningOperations(),
        fetchOperationLogsSummary(24),
      ])
      runningItems.value = runRes.items || []
      runningCount.value = Number(runRes.running_count || 0)
      runningAsOf.value = runRes.as_of || null
      logsSummary.value = sumRes
    } else {
      const [listRes, sumRes, runRes] = await Promise.all([
        fetchOperationLogs({
          module: logFilters.module || undefined,
          action: logFilters.action || undefined,
          status: logFilters.status || undefined,
          target_id: logFilters.target_id.trim() || undefined,
          q: logFilters.q.trim() || undefined,
          hours: logFilters.hours || undefined,
          page: logFilters.page,
          page_size: logFilters.pageSize,
        }),
        fetchOperationLogsSummary(24),
        fetchRunningOperations().catch(() => ({ as_of: '', running_count: 0, items: [] })),
      ])
      logsList.value = listRes.items
      logsTotal.value = listRes.total
      logsModules.value = listRes.modules
      logsModuleOptions.value = Array.isArray(listRes.module_options) ? listRes.module_options : []
      logsSummary.value = sumRes
      runningItems.value = runRes.items || []
      runningCount.value = Number(runRes.running_count || 0)
      runningAsOf.value = runRes.as_of || null
    }
    if (manual === true) toast.success('已刷新')
  } catch (err) {
    toast.error(extractErrorMessage(err, '加载运行日志失败'))
  } finally {
    logsLoading.value = false
    syncRunningPoll()
  }
}

function selectRunningFilter() {
  logFilters.status = logFilters.status === 'running' ? '' : 'running'
  applyLogFilters()
}

const activeLogIndex = computed(() =>
  activeLogId.value === null ? -1 : logsList.value.findIndex((it) => it.id === activeLogId.value),
)

function closeLogDrawer() {
  detailDrawerOpen.value = false
  activeLogId.value = null
  selectedLogDetail.value = null
}

async function openLogDetail(item: OperationLogItem) {
  activeLogId.value = item.id
  detailDrawerOpen.value = true
  detailLoading.value = true
  try {
    const detail = await fetchOperationLogDetail(item.id)
    if (activeLogId.value === item.id) {
      selectedLogDetail.value = detail
    }
  } catch (err) {
    toast.error(extractErrorMessage(err, '加载日志明细失败'))
    if (!selectedLogDetail.value) {
      closeLogDrawer()
    }
  } finally {
    if (activeLogId.value === item.id) {
      detailLoading.value = false
    }
  }
}

function stepLogDetail(delta: -1 | 1) {
  const idx = activeLogIndex.value
  if (idx < 0) return
  const next = logsList.value[idx + delta]
  if (next) {
    void openLogDetail(next)
  }
}

async function copyLogDetailJson() {
  if (!selectedLogDetail.value) return
  const text = JSON.stringify(selectedLogDetail.value, null, 2)
  const ok = await copyToClipboard(text)
  if (ok) {
    toast.success('已复制日志明细 JSON')
  } else {
    toast.error('复制失败，请手动选中复制')
  }
}

function logEntryLevelClass(level: string) {
  const lv = String(level || '').toLowerCase()
  if (lv === 'error' || lv === 'fatal') return 'text-rose-500'
  if (lv === 'warn' || lv === 'warning') return 'text-amber-500'
  return 'text-sky-500'
}

async function handlePurgeLogs() {
  const ok = await confirmDialog({
    title: '确认清理 30 天前的运行日志？',
    description: '将彻底删除 30 天以前的历史运行日志与明细，不影响最近 30 天的记录。',
    confirmText: '确认清理',
    variant: 'destructive',
  })
  if (!ok) return
  try {
    const res = await purgeOperationLogs(30)
    toast.success(`已清理 ${res.deleted} 条超过 30 天的日志`)
    await loadLogs()
  } catch (err) {
    toast.error(extractErrorMessage(err, '清理失败'))
  }
}

// ---------------- Tab 2: Global Scheduler Pause ----------------
const quotaLoading = ref(false)
const schedulerCalendarRef = ref<InstanceType<typeof SchedulerCalendarSection> | null>(null)
const schedulerRefreshing = computed(() => quotaLoading.value || Boolean(schedulerCalendarRef.value?.loading))

async function refreshSchedulerTab() {
  const [quota, calendar] = await Promise.all([loadQuota(), schedulerCalendarRef.value?.refresh?.()])
  if (quota && calendar) toast.success('已刷新')
}
const quotaStatus = ref<QuotaRuntimeStatus | null>(null)
const quotaForm = reactive({
  pause_reason: '',
})

async function loadQuota() {
  quotaLoading.value = true
  try {
    const res = await fetchQuotaStatus()
    quotaStatus.value = res
    quotaForm.pause_reason = res.config.pause_reason || ''
    return true
  } catch (err) {
    toast.error(extractErrorMessage(err, '加载全局调度状态失败'))
  } finally {
    quotaLoading.value = false
  }
}

async function handleTogglePause() {
  try {
    if (quotaStatus.value?.config.scheduler_paused) {
      await resumeSchedulerGlobal()
      toast.success('已恢复全局后台调度')
    } else {
      await pauseSchedulerGlobal(quotaForm.pause_reason.trim() || '管理员手动暂停')
      toast.success('已暂停全局后台调度')
    }
    await loadQuota()
  } catch (err) {
    toast.error(extractErrorMessage(err, '操作失败'))
  }
}

// ---------------- Tab 3: Health Probes & Metrics ----------------
const probesLoading = ref(false)
const probes = ref<HealthProbeItem[]>([])
const probesOk = ref(true)
const prometheusText = ref('')

async function loadProbesAndMetrics(forceRefresh = false) {
  probesLoading.value = true
  try {
    const [pRes, mText] = await Promise.all([fetchHealthProbes(forceRefresh), fetchPrometheusMetricsText()])
    probes.value = pRes.probes
    probesOk.value = pRes.ok
    prometheusText.value = mText
  } catch (err) {
    toast.error(extractErrorMessage(err, '探针检查失败'))
  } finally {
    probesLoading.value = false
  }
}

// ---------------- Tab 4: Backup, Config-as-Code & Security ----------------
const backupLoading = ref(false)
const creatingBackup = ref(false)
const uploadingBackup = ref(false)
const backupZipInputRef = ref<HTMLInputElement | null>(null)
const configJsonInputRef = ref<HTMLInputElement | null>(null)
const backups = ref<BackupSnapshotItem[]>([])
const securityStatus = ref<SecurityStatusResult | null>(null)
function maskSessionIp(ip: string | null): string {
  const address = ip?.trim().replace(/^::ffff:/i, '') || ''
  const ipv4 = address.match(/^(\d{1,3}\.\d{1,3}\.\d{1,3})\.\d{1,3}(?::\d+)?$/)
  if (ipv4) return ipv4[1] + '.*'
  if (address.includes(':')) {
    const prefix = address.replace(/^\[/, '').split('::')[0].split(':').slice(0, 3).join(':')
    return prefix ? prefix + ':…' : '::…'
  }
  return '未知 IP'
}

const sessions = ref<AuthSessionItem[]>([])
const configJsonText = ref('')
const configDiffPreview = ref<string>('')
const backupTag = ref('')
const manualIncludeSecrets = ref(false)
watch(activeTab, (tab) => {
  if (tab !== 'backup') manualIncludeSecrets.value = false
})

async function loadBackupAndSecurity() {
  if (!canReadAudit.value) return
  backupLoading.value = true
  try {
    const [bRes, secRes, sessRes] = await Promise.all([
      fetchBackupList(),
      fetchSecurityStatus(),
      fetchAuthSessions(),
    ])
    backups.value = bRes.items
    securityStatus.value = secRes
    sessions.value = sessRes.items
  } catch (err) {
    toast.error(extractErrorMessage(err, '加载备份与安全信息失败'))
  } finally {
    backupLoading.value = false
  }
}

async function handleCreateBackup() {
  if (!canWriteUser.value || creatingBackup.value) return
  creatingBackup.value = true
  try {
    const res = await createBackupSnapshot({
      tag: backupTag.value.trim() || undefined,
      include_secrets: manualIncludeSecrets.value,
    })
    toast.success('备份快照创建成功', { description: res.filename })
    backupTag.value = ''
    await loadBackupAndSecurity()
  } catch (err) {
    toast.error(extractErrorMessage(err, '创建备份失败'))
  } finally {
    manualIncludeSecrets.value = false
    creatingBackup.value = false
  }
}

function triggerUploadBackupZip() {
  if (!canWriteUser.value || uploadingBackup.value) return
  backupZipInputRef.value?.click()
}

async function handleBackupZipSelected(ev: Event) {
  const input = ev.target as HTMLInputElement | null
  const file = input?.files?.[0]
  if (input) input.value = ''
  if (!file) return
  if (!file.name.toLowerCase().endsWith('.zip')) {
    toast.error('仅支持上传 .zip 格式的备份快照文件')
    return
  }
  if (file.size > 50 * 1024 * 1024) {
    toast.error('备份快照超过 50 MB 大小限制')
    return
  }
  uploadingBackup.value = true
  try {
    const res = await uploadBackupSnapshotZip(file)
    toast.success('本地备份快照上传成功', { description: res.filename })
    await loadBackupAndSecurity()
  } catch (err) {
    toast.error(extractErrorMessage(err, '上传备份快照失败'))
  } finally {
    uploadingBackup.value = false
  }
}

const backupPreview = ref<BackupRestoreResult | null>(null)

function restoreScope(result: BackupRestoreResult) {
  return result.can_full_database_restore ? '可恢复全部数据或仅恢复配置' : '仅可恢复配置'
}

async function handleRestoreBackup(filename: string, dryRun: boolean, mode: BackupRestoreMode = 'config_only') {
  if (!dryRun && mode === 'full_database') {
    const ok = await confirmDialog({
      title: `确认整库还原「${filename}」？`,
      description:
        '这会用备份中的 SQLite 数据库完整覆盖当前的追剧任务、网盘账号、订阅、日志与播放记录（恢复前会自动留存一份恢复前安全快照）。',
      confirmText: '确认整库还原',
      variant: 'destructive',
    })
    if (!ok) return
  } else if (!dryRun) {
    const ok = await confirmDialog({
      title: `确认从「${filename}」仅恢复配置？`,
      description: '将覆盖当前的系统设置、302 播放与调度配置，不影响现有追剧任务与网盘账号。',
      confirmText: '确认恢复配置',
      variant: 'default',
    })
    if (!ok) return
  }
  try {
    const res = await restoreBackupSnapshot(filename, dryRun, {
      mode,
      confirm: !dryRun && mode === 'full_database',
    })
    if (dryRun) {
      backupPreview.value = res
    }
    toast.success(
      dryRun
        ? '恢复预检通过'
        : mode === 'full_database'
          ? '整库快照恢复完成'
          : '声明式配置恢复完成',
      {
        description: dryRun
          ? `${restoreScope(res)}（共 ${res.files?.length || 0} 项校验通过）`
          : `${res.message || '已写入配置与数据'}${res.safety_backup ? `（恢复前安全备份：${res.safety_backup}）` : ''}`,
      },
    )
    if (!dryRun) {
      backupPreview.value = null
      await loadBackupAndSecurity()
    }
  } catch (err) {
    toast.error(extractErrorMessage(err, '恢复失败'))
  }
}

async function handleDownloadBackup(filename: string) {
  try {
    const blob = await downloadBackupSnapshotBlob(filename)
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = filename
    document.body.appendChild(a)
    a.click()
    a.remove()
    URL.revokeObjectURL(url)
  } catch (err) {
    toast.error(extractErrorMessage(err, '下载备份失败'))
  }
}

async function handleDeleteBackup(filename: string) {
  const ok = await confirmDialog({
    title: `确认删除备份快照「${filename}」？`,
    description: '删除后该本地备份压缩包无法找回，请确认已下载留存或不再需要。',
    confirmText: '确认删除',
    variant: 'destructive',
  })
  if (!ok) return
  try {
    await deleteBackupSnapshot(filename)
    toast.success(`已删除备份 ${filename}`)
    await loadBackupAndSecurity()
  } catch (err) {
    toast.error(extractErrorMessage(err, '删除失败'))
  }
}

async function handleExportConfig(downloadFile = false) {
  try {
    const cfg = await exportDeclarativeConfig()
    const text = JSON.stringify(cfg, null, 2)
    configJsonText.value = text
    if (downloadFile) {
      const blob = new Blob([text], { type: 'application/json;charset=utf-8' })
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      const stamp = new Date().toISOString().slice(0, 19).replace(/[-:T]/g, '')
      a.href = url
      a.download = `cloudautostrm-config-${stamp}.json`
      document.body.appendChild(a)
      a.click()
      a.remove()
      URL.revokeObjectURL(url)
      toast.success('已下载脱敏配置 .json 文件')
    } else {
      toast.success('已导出配置（敏感凭据已自动脱敏）')
    }
  } catch (err) {
    toast.error(extractErrorMessage(err, '导出配置失败'))
  }
}

function triggerSelectConfigJson() {
  if (!canWriteUser.value) return
  configJsonInputRef.value?.click()
}

async function handleConfigJsonSelected(ev: Event) {
  const input = ev.target as HTMLInputElement | null
  const file = input?.files?.[0]
  if (input) input.value = ''
  if (!file) return
  try {
    const text = await file.text()
    JSON.parse(text)
    configJsonText.value = text
    toast.info(`已载入 ${file.name}，正在预览配置差异...`)
    await handleImportConfig(true)
  } catch (err) {
    toast.error(extractErrorMessage(err, '所选文件不是有效的 JSON 配置文件'))
  }
}

async function handleImportConfig(dryRun: boolean) {
  try {
    const parsed = JSON.parse(configJsonText.value || '{}')
    const res = await importDeclarativeConfig(parsed, dryRun)
    configDiffPreview.value = JSON.stringify(dryRun ? res.diff : res.applied, null, 2)
    toast.success(dryRun ? '配置差异预检完成' : '配置已成功应用')
  } catch (err) {
    toast.error(extractErrorMessage(err, '导入失败'))
  }
}

async function handleRevokeSession(id: number) {
  try {
    await revokeAuthSession(id)
    toast.success(`已注销会话 #${id}`)
    await loadBackupAndSecurity()
  } catch (err) {
    toast.error(extractErrorMessage(err, '注销失败'))
  }
}

async function handleRevokeOthers() {
  const ok = await confirmDialog({
    title: '确认注销其他全部设备？',
    description: '除当前浏览器外，其余所有已登录设备都需要重新输入账号密码。',
    confirmText: '确认注销',
    variant: 'destructive',
  })
  if (!ok) return
  try {
    const res = await revokeOtherAuthSessions()
    toast.success(`已注销 ${res.revoked} 个其他设备会话`)
    await loadBackupAndSecurity()
  } catch (err) {
    toast.error(extractErrorMessage(err, '操作失败'))
  }
}

const logFilterKeys = ['module', 'action', 'status', 'target_id', 'q', 'hours'] as const

function currentLogQuery() {
  const query = { ...route.query }
  for (const key of logFilterKeys) {
    const value = logFilters[key]
    if (value) query[key] = String(value)
    else delete query[key]
  }
  return query
}

function applyLogFilters() {
  logFilters.page = 1
  const query = currentLogQuery()
  // 路由变化时由下方的 watcher 加载，避免同一次筛选请求两次。
  if (logFilterKeys.some(key => query[key] !== route.query[key])) {
    void router.replace({ path: route.path, query, hash: route.hash })
  } else {
    void loadLogs()
  }
}

function switchTab(tab: string) {
  const query = currentLogQuery()
  query.tab = tab
  delete query.sub
  void router.replace({ path: route.path, query, hash: route.hash })
}

function loadActiveTab() {
  const tab = activeTab.value
  if (tab !== 'logs' && detailDrawerOpen.value) {
    closeLogDrawer()
  }
  stopRunningPoll()
  if (tab === 'logs') loadLogs()
  else if (tab === 'scheduler') loadQuota()
  else if (tab === 'probes') loadProbesAndMetrics()
  else if (tab === 'backup') loadBackupAndSecurity()
}

function applyRouteQueryFilters() {
  const q = route.query
  logFilters.module = typeof q.module === 'string' ? q.module : ''
  logFilters.action = typeof q.action === 'string' ? q.action : ''
  logFilters.status = typeof q.status === 'string' ? q.status : ''
  logFilters.target_id = typeof q.target_id === 'string' ? q.target_id : ''
  logFilters.q = typeof q.q === 'string' ? q.q : ''
  if (typeof q.hours === 'string' && /^\d+$/.test(q.hours.trim())) {
    logFilters.hours = Math.max(1, Math.min(2160, Number(q.hours.trim())))
  } else {
    logFilters.hours = null
  }
  if (typeof q.tab === 'string') {
    const t = q.tab.trim()
    let desired: OpsTab = activeTab.value
    if (t === 'audit') {
      desired = 'audit'
    } else if (t === 'logs') {
      desired = String(q.sub || '') === 'audit' ? 'audit' : 'logs'
    } else if (t === 'calendar' || t === 'quota' || t === 'scheduler') {
      desired = 'scheduler'
    } else if (t === 'diagnostics') {
      desired = 'diagnostics'
    } else if (t === 'probes') {
      desired = String(q.sub || '') === 'diagnostics' ? 'diagnostics' : 'probes'
    } else if (t === 'cache' || t === 'maintenance') {
      desired = 'cache'
    } else if (t === 'backup') {
      desired = String(q.sub || '') === 'cache' ? 'cache' : 'backup'
    } else if (t === 'playback') {
      desired = 'playback'
    }
    activeTab.value = AUDIT_ONLY_TABS.has(desired) && !canReadAudit.value ? 'logs' : desired
  }
}

function changeLogModule() {
  logFilters.action = ''
  applyLogFilters()
}

function quickSelectModule(mod: string, status = '') {
  logFilters.module = mod
  logFilters.status = status
  logFilters.target_id = ''
  logFilters.action = ''
  if (!mod && !status) {
    logFilters.hours = null
    logFilters.q = ''
  }
  applyLogFilters()
}

function clearHoursFilter() {
  logFilters.hours = null
  applyLogFilters()
}

function clearTargetFilter() {
  logFilters.target_id = ''
  logFilters.q = ''
  applyLogFilters()
}

async function maybeAutoAckFromRoute() {
  if (route.query.ack !== '1' || !canWriteTask.value) return
  try {
    await ackOperationLogs(undefined, { silentToast: true })
  } catch (err) {
    console.warn('[F-074] auto ack failed:', err)
  } finally {
    const nextQuery = { ...route.query }
    delete nextQuery.ack
    void router.replace({ path: route.path, query: nextQuery })
  }
}

watch(
  () => route.query,
  () => {
    const prevTab = activeTab.value
    applyRouteQueryFilters()
    void maybeAutoAckFromRoute()
    if (activeTab.value !== prevTab) {
      loadActiveTab()
    } else if (activeTab.value === 'logs') {
      loadLogs()
    }
  },
)

onMounted(() => {
  pageDisposed = false
  applyRouteQueryFilters()
  void maybeAutoAckFromRoute()
  loadActiveTab()
})

onBeforeUnmount(() => {
  pageDisposed = true
  stopRunningPoll()
})
</script>

<template>
  <div class="space-y-6">
    <PageHeader
      title="运维与日志中心"
      subtitle="统一汇集运行日志、播放记录、调度日历、健康探针与诊断包、缓存维护、备份快照与审计日志。"
      :icon="ScrollText"
    />

    <!-- 日志、审计和播放共用底部留白，连同主区域的留白避开右下角助手。 -->
    <div class="mx-auto max-w-[1680px] px-4 pb-56 sm:px-6">
      <PageFrame>
      <SettingsSubRail
        :items="visibleTabs"
        :model-value="activeTab"
        :top-divider="false"
        aria-label="运维与日志导航"
        @update:model-value="switchTab"
      >
      <div class="space-y-6">
      <!-- ================= Tab: 播放记录与质量分析 ================= -->
      <div v-if="activeTab === 'playback'">
        <Dl302Section mode="analytics" />
      </div>

      <!-- ================= Tab: 系统审计日志 ================= -->
      <div v-if="activeTab === 'audit'">
        <AuditLogSection />
      </div>

      <!-- ================= Tab 1: 模块运行日志 ================= -->
      <div v-if="activeTab === 'logs'" class="space-y-5">
        <div class="grid grid-cols-2 gap-3 lg:grid-cols-4">
          <div class="glass-tile">
            <div class="glass-tile__top"><span class="glass-tile__label">24h 总记录</span></div>
            <div class="glass-tile__value">{{ logsSummary?.total ?? 0 }}</div>
          </div>
          <div class="glass-tile">
            <div class="glass-tile__top"><span class="glass-tile__label">成功</span></div>
            <div class="glass-tile__value text-emerald-500">{{ logsSummary?.by_status?.success ?? 0 }}</div>
          </div>
          <div class="glass-tile">
            <div class="glass-tile__top"><span class="glass-tile__label">失败</span></div>
            <div class="glass-tile__value text-rose-500">{{ logsSummary?.by_status?.failed ?? 0 }}</div>
            <p v-if="logsSummary?.scope_detail" class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">
              {{ logsSummary.scope_detail }}
            </p>
          </div>
          <div class="glass-tile">
            <div class="glass-tile__top"><span class="glass-tile__label">部分/跳过/停止</span></div>
            <div class="glass-tile__value text-amber-500">
              {{
                (logsSummary?.by_status?.partial ?? 0) +
                (logsSummary?.by_status?.skipped ?? 0) +
                (logsSummary?.by_status?.stopped ?? 0)
              }}
            </div>
          </div>
        </div>

        <div class="mp-card p-4 space-y-4">
          <!-- 快捷板块筛选（含一键切到网盘账号日志） -->
          <div class="flex flex-wrap items-center gap-1.5 text-xs">
            <button
              v-for="pill in [
                { key: 'all', label: '全部日志', icon: null, mod: '', st: '' },
                { key: 'drive', label: '网盘账号', icon: HardDrive, mod: 'drive_account', st: '' },
                { key: 'organize', label: '监控整理', icon: FolderSync, mod: 'monitor_organize', st: '' },
                { key: 'notify', label: '通知推送', icon: Bell, mod: 'notify', st: '' },
                { key: 'failed', label: '仅看失败', icon: AlertTriangle, mod: logFilters.module, st: 'failed' },
              ]"
              :key="pill.key"
              type="button"
              class="inline-flex items-center gap-1.5 rounded-full border px-3 py-1 transition-colors cursor-pointer"
              :class="
                (pill.key === 'failed'
                  ? logFilters.status === 'failed'
                  : pill.key === 'all'
                    ? !logFilterKeys.some(key => logFilters[key])
                    : logFilters.module === pill.mod && logFilters.status === pill.st)
                  ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.14)] font-medium text-[hsl(var(--primary))]'
                  : 'border-[hsl(var(--border))] bg-[hsl(var(--background))] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
              "
              @click="quickSelectModule(pill.mod, pill.st)"
            >
              <component :is="pill.icon" v-if="pill.icon" class="h-3.5 w-3.5 shrink-0" />
              <span>{{ pill.label }}</span>
            </button>
            <button
              v-if="logFilters.hours"
              type="button"
              class="inline-flex items-center gap-1 rounded-full border border-sky-500/40 bg-sky-500/10 px-2.5 py-1 font-medium text-sky-600 hover:opacity-75 dark:text-sky-300"
              :aria-label="`清除近 ${logFilters.hours} 小时筛选`"
              @click="clearHoursFilter"
            >
              近 {{ logFilters.hours }} 小时
              <X class="h-3 w-3" aria-hidden="true" />
            </button>
            <span
              v-if="logFilters.target_id"
              class="inline-flex items-center gap-1 rounded-full border border-sky-500/40 bg-sky-500/10 px-2.5 py-1 text-[11px] font-medium text-sky-600 dark:text-sky-300"
            >
              已限定对象 #{{ logFilters.target_id }}{{ logFilters.q ? ` (${logFilters.q})` : '' }}
              <button type="button" class="ml-0.5 hover:opacity-75 cursor-pointer" @click="clearTargetFilter">
                <X class="h-3 w-3" />
              </button>
            </span>
          </div>

          <div class="flex flex-wrap items-center gap-2.5">
            <select
              v-model="logFilters.module"
              class="h-9 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-3 text-xs text-[hsl(var(--foreground))]"
              @change="changeLogModule"
            >
              <option value="">全部模块</option>
              <option v-for="opt in moduleSelectOptions" :key="opt.code" :value="opt.code">{{ opt.label }}</option>
            </select>
            <select
              v-model="logFilters.status"
              class="h-9 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-3 text-xs text-[hsl(var(--foreground))]"
              @change="applyLogFilters"
            >
              <option value="">全部状态</option>
              <option value="running">进行中</option>
              <option value="success">成功</option>
              <option value="partial">部分成功</option>
              <option value="failed">失败</option>
              <option value="skipped">跳过</option>
              <option value="stopped">停止</option>
            </select>
            <button
              type="button"
              class="inline-flex h-9 items-center gap-1.5 rounded-xl border px-3 text-xs font-medium transition cursor-pointer"
              :class="
                isRunningView
                  ? 'border-indigo-500/50 bg-indigo-500/15 text-indigo-500'
                  : runningCount > 0
                    ? 'border-indigo-500/35 bg-indigo-500/10 text-indigo-500 hover:bg-indigo-500/15'
                    : 'border-[hsl(var(--border))] bg-[hsl(var(--background))] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
              "
              @click="selectRunningFilter"
            >
              <span
                class="h-2 w-2 rounded-full"
                :class="runningCount > 0 ? 'animate-pulse bg-indigo-500' : 'bg-[hsl(var(--muted-foreground)/0.4)]'"
              />
              <span>运行中 {{ runningCount }}</span>
            </button>
            <Input
              v-model="logFilters.q"
              placeholder="搜索摘要 / 目标名称..."
              class="h-9 w-56 text-xs"
              @keyup.enter="applyLogFilters"
            />
            <Button size="sm" variant="outline" :disabled="logsLoading" @click="loadLogs(true)">
              <RefreshCw class="mr-1 h-3.5 w-3.5" :class="logsLoading ? 'animate-spin' : ''" />
              刷新
            </Button>
            <Button v-if="canWriteTask && !isRunningView" size="sm" variant="outline" @click="handlePurgeLogs">
              <Trash2 class="mr-1 h-3.5 w-3.5" />
              清理 30 天前
            </Button>
          </div>

          <template v-if="isRunningView">
            <div class="flex items-center justify-between text-[11px] text-[hsl(var(--muted-foreground))]">
              <span>实时聚合进行中任务（每 5 秒自动刷新，零写库）</span>
              <span v-if="runningAsOf">更新于 {{ formatTime(runningAsOf) }}</span>
            </div>
            <div
              v-if="!filteredRunningItems.length && !logsLoading"
              class="py-10 text-center text-sm text-[hsl(var(--muted-foreground))]"
            >
              当前暂无正在运行的后台任务
            </div>
            <template v-else>
              <!-- Mobile running cards (< md) -->
              <div class="space-y-2.5 md:hidden">
                <div
                  v-for="item in filteredRunningItems"
                  :key="`mr-${item.id}`"
                  class="space-y-2 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--card))] p-3"
                >
                  <div class="flex items-center justify-between gap-2">
                    <span class="rounded-md bg-[hsl(var(--muted)/0.7)] px-2 py-0.5 text-[11px] font-medium text-[hsl(var(--foreground))]">
                      {{ moduleLabelFor(item.module, item.module_label) }}
                    </span>
                    <div class="flex items-center gap-2">
                      <span
                        class="inline-flex rounded-full border px-2 py-0.5 text-[11px] font-medium"
                        :class="item.stale ? 'bg-amber-500/15 text-amber-500 border-amber-500/30' : statusBadgeClass('running')"
                      >
                        {{ item.stale ? '疑似卡滞' : '进行中' }}
                      </span>
                      <span class="text-[11px] text-[hsl(var(--muted-foreground))]">{{ formatDurationMs(item.elapsed_ms) }}</span>
                    </div>
                  </div>
                  <div class="break-words text-[13px] font-medium text-[hsl(var(--foreground))]">{{ item.name }}</div>
                  <div class="space-y-1 text-xs text-[hsl(var(--muted-foreground))]">
                    <div class="flex items-center justify-between gap-2">
                      <span class="truncate" :title="actionLabel(item.stage || item.action)">{{ actionLabel(item.stage || item.action) }}<span v-if="formatRunningProgressText(item)"> · {{ formatRunningProgressText(item) }}</span></span>
                      <span v-if="getRunningProgressPercent(item) !== null" class="shrink-0 text-[11px] font-medium text-indigo-400">
                        {{ getRunningProgressPercent(item) }}%
                      </span>
                    </div>
                    <div v-if="getRunningProgressPercent(item) !== null" class="h-1.5 w-full overflow-hidden rounded-full bg-[hsl(var(--muted)/0.6)]">
                      <div class="h-full rounded-full bg-indigo-500 transition-all duration-300" :style="{ width: `${getRunningProgressPercent(item)}%` }" />
                    </div>
                  </div>
                  <div class="text-[11px] text-[hsl(var(--muted-foreground))]" :title="item.source">来源：{{ runningSourceLabel(item.source) }}</div>
                </div>
              </div>

              <!-- Desktop table (>= md) -->
              <div class="hidden overflow-x-auto md:block">
                <table class="mp-table w-full text-left text-xs">
                <thead class="border-b border-[hsl(var(--border)/0.7)] text-[hsl(var(--muted-foreground))]">
                  <tr>
                    <th class="py-2 pr-3">模块</th>
                    <th class="py-2 pr-3">任务名称</th>
                    <th class="py-2 pr-3">阶段 / 进度</th>
                    <th class="py-2 pr-3">来源</th>
                    <th class="py-2 pr-3">状态</th>
                    <th class="py-2 text-right">已运行</th>
                  </tr>
                </thead>
                <tbody class="divide-y divide-[hsl(var(--border)/0.45)]">
                  <tr v-for="item in filteredRunningItems" :key="item.id" class="hover:bg-[hsl(var(--accent)/0.4)]">
                    <td class="whitespace-nowrap py-2.5 pr-3 font-medium">{{ moduleLabelFor(item.module, item.module_label) }}</td>
                    <td class="max-w-xs truncate py-2.5 pr-3" :title="item.name">{{ item.name }}</td>
                    <td class="py-2.5 pr-3 text-[hsl(var(--muted-foreground))]">
                      <div class="space-y-1 min-w-[180px]">
                        <div class="flex items-center justify-between gap-2 text-xs">
                          <span class="truncate" :title="actionLabel(item.stage || item.action)">{{ actionLabel(item.stage || item.action) }}<span v-if="formatRunningProgressText(item)"> · {{ formatRunningProgressText(item) }}</span></span>
                          <span
                            v-if="getRunningProgressPercent(item) !== null"
                            class="shrink-0 text-[11px] font-medium text-indigo-400"
                          >
                            {{ getRunningProgressPercent(item) }}%
                          </span>
                        </div>
                        <div
                          v-if="getRunningProgressPercent(item) !== null"
                          class="h-1.5 w-full overflow-hidden rounded-full bg-[hsl(var(--muted)/0.6)]"
                        >
                          <div
                            class="h-full rounded-full bg-indigo-500 transition-all duration-300"
                            :style="{ width: `${getRunningProgressPercent(item)}%` }"
                          />
                        </div>
                      </div>
                    </td>
                    <td class="whitespace-nowrap py-2.5 pr-3 text-[hsl(var(--muted-foreground))]" :title="item.source">{{ runningSourceLabel(item.source) }}</td>
                    <td class="whitespace-nowrap py-2.5 pr-3">
                      <span
                        class="inline-flex rounded-full border px-2 py-0.5 text-[11px] font-medium"
                        :class="item.stale ? 'bg-amber-500/15 text-amber-500 border-amber-500/30' : statusBadgeClass('running')"
                      >
                        {{ item.stale ? '疑似卡滞' : '进行中' }}
                      </span>
                    </td>
                    <td class="whitespace-nowrap py-2.5 text-right text-[hsl(var(--muted-foreground))]">
                      {{ formatDurationMs(item.elapsed_ms) }}
                    </td>
                  </tr>
                </tbody>
              </table>
              </div>
            </template>
          </template>

          <template v-else>
            <div v-if="!logsList.length && !logsLoading" class="py-10 text-center text-sm text-[hsl(var(--muted-foreground))]">
              暂无符合条件的运行日志记录
            </div>
            <template v-else>
              <!-- Mobile history cards (< md) -->
              <div class="divide-y divide-[hsl(var(--border)/0.6)] overflow-hidden rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--card))] md:hidden">
                <div
                  v-for="item in logsList"
                  :key="`ml-${item.id}`"
                  class="space-y-1.5 px-3.5 py-3 transition-colors active:bg-[hsl(var(--accent)/0.45)] cursor-pointer"
                  :class="activeLogId === item.id && detailDrawerOpen ? 'bg-[hsl(var(--primary)/0.08)]' : ''"
                  @click="openLogDetail(item)"
                >
                  <div class="flex items-center justify-between gap-2">
                    <div class="flex min-w-0 items-center gap-1.5">
                      <span class="shrink-0 font-medium text-xs text-[hsl(var(--foreground))]">{{ moduleLabel(item.module) }}</span>
                      <span class="truncate text-[11px] text-[hsl(var(--muted-foreground))]" :title="actionLabel(item.action)">· {{ actionLabel(item.action) }}</span>
                    </div>
                    <span class="inline-flex shrink-0 rounded-full border px-2 py-0.5 text-[11px] font-medium" :class="statusBadgeClass(item.status)">
                      {{ statusLabel(item.status) }}
                    </span>
                  </div>
                  <div class="line-clamp-2 break-words text-xs text-[hsl(var(--foreground)/0.9)]">
                    {{ logTargetText(item.summary || item.target_name) || '-' }}
                  </div>
                  <div class="flex items-center justify-between gap-2 pt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                    <span>{{ formatTime(item.created_at) }} · {{ item.duration_ms }} ms</span>
                    <span class="font-medium text-[hsl(var(--primary))]">查看明细 ›</span>
                  </div>
                </div>
              </div>

              <!-- Desktop table (>= md) -->
              <div class="hidden overflow-x-auto md:block">
                <table class="mp-table w-full text-left text-xs">
                <thead class="border-b border-[hsl(var(--border)/0.7)] text-[hsl(var(--muted-foreground))]">
                  <tr>
                    <th class="py-2 pr-2">时间</th>
                    <th class="py-2 pr-2">模块</th>
                    <th class="py-2 pr-2">动作</th>
                    <th class="py-2 pr-2">状态</th>
                    <th class="py-2 pr-2">摘要</th>
                    <th class="py-2 pr-2 text-right">耗时</th>
                    <th class="py-2 text-right">明细</th>
                  </tr>
                </thead>
                <tbody class="divide-y divide-[hsl(var(--border)/0.45)]">
                  <tr
                    v-for="item in logsList"
                    :key="item.id"
                    class="cursor-pointer transition-colors hover:bg-[hsl(var(--accent)/0.4)]"
                    :class="activeLogId === item.id && detailDrawerOpen ? 'bg-[hsl(var(--primary)/0.08)]' : ''"
                    @click="openLogDetail(item)"
                  >
                    <td class="whitespace-nowrap py-2 pr-2 text-[11px] text-[hsl(var(--muted-foreground))]">{{ formatTime(item.created_at) }}</td>
                    <td class="whitespace-nowrap py-2 pr-2 font-medium">{{ moduleLabel(item.module) }}</td>
                    <td class="max-w-[110px] truncate py-2 pr-2 text-[hsl(var(--muted-foreground))]" :title="actionLabel(item.action)">{{ actionLabel(item.action) }}</td>
                    <td class="whitespace-nowrap py-2 pr-2">
                      <span class="inline-flex rounded-full border px-2 py-0.5 text-[11px] font-medium" :class="statusBadgeClass(item.status)">
                        {{ statusLabel(item.status) }}
                      </span>
                    </td>
                    <td class="max-w-[230px] truncate py-2 pr-2 xl:max-w-sm" :title="logTargetText(item.summary)">{{ logTargetText(item.summary || item.target_name) || '-' }}</td>
                    <td class="whitespace-nowrap py-2 pr-2 text-right text-[11px] tabular-nums text-[hsl(var(--muted-foreground))]">{{ formatDurationMs(item.duration_ms) }}</td>
                    <td class="whitespace-nowrap py-2 text-right">
                      <Button size="sm" variant="ghost" class="h-7 px-2 text-xs" @click.stop="openLogDetail(item)">查看</Button>
                    </td>
                  </tr>
                </tbody>
              </table>
              </div>
            </template>

            <div v-if="logsTotal > logFilters.pageSize" class="flex items-center justify-between pt-2 text-xs text-[hsl(var(--muted-foreground))]">
              <span>共 {{ logsTotal }} 条记录，第 {{ logFilters.page }} 页</span>
              <div class="flex gap-2">
                <Button size="sm" variant="outline" :disabled="logFilters.page <= 1" @click="logFilters.page--; loadLogs()">上一页</Button>
                <Button
                  size="sm"
                  variant="outline"
                  :disabled="logFilters.page * logFilters.pageSize >= logsTotal"
                  @click="logFilters.page++; loadLogs()"
                >
                  下一页
                </Button>
              </div>
            </div>
          </template>
        </div>

        <!-- F-140: 日志明细居中宽弹窗（纯前端 Teleport + 遮罩点击/ESC 关闭 + 独立滚动 + 上/下一条切换） -->
        <BaseModal
      :open="Boolean(detailDrawerOpen)"
      hide-header
      width="max-w-3xl"
      z-class="z-[82]"
      @close="closeLogDrawer"
    >
                <!-- 弹窗顶栏 -->
                <div class="flex items-center justify-between gap-3 border-b border-[hsl(var(--border)/0.45)] px-5 py-4">
                  <div class="min-w-0">
                    <div class="flex flex-wrap items-center gap-2">
                      <span class="text-sm font-semibold text-[hsl(var(--foreground))]">
                        日志明细 #{{ selectedLogDetail?.id ?? activeLogId }}
                      </span>
                      <span
                        v-if="selectedLogDetail"
                        class="inline-flex rounded-full border px-2 py-0.5 text-[11px] font-medium"
                        :class="statusBadgeClass(selectedLogDetail.status)"
                      >
                        {{ statusLabel(selectedLogDetail.status) }}
                      </span>
                    </div>
                    <div v-if="selectedLogDetail" class="mt-0.5 truncate text-xs text-[hsl(var(--muted-foreground))]">
                      {{ moduleLabel(selectedLogDetail.module) }} / {{ actionLabel(selectedLogDetail.action) }} · {{ formatTime(selectedLogDetail.created_at) }}
                    </div>
                  </div>
                  <div class="flex shrink-0 items-center gap-1">
                    <Button
                      size="sm"
                      variant="ghost"
                      title="上一条"
                      :disabled="activeLogIndex <= 0"
                      @click="stepLogDetail(-1)"
                    >
                      <ChevronLeft class="h-4 w-4" />
                    </Button>
                    <Button
                      size="sm"
                      variant="ghost"
                      title="下一条"
                      :disabled="activeLogIndex < 0 || activeLogIndex >= logsList.length - 1"
                      @click="stepLogDetail(1)"
                    >
                      <ChevronRight class="h-4 w-4" />
                    </Button>
                    <Button
                      size="sm"
                      variant="outline"
                      title="复制完整 JSON"
                      :disabled="!selectedLogDetail"
                      @click="copyLogDetailJson"
                    >
                      <Copy class="mr-1 h-3.5 w-3.5" />
                      复制
                    </Button>
                    <Button size="sm" variant="ghost" title="关闭 (ESC)" @click="closeLogDrawer">
                      <X class="h-4 w-4" />
                    </Button>
                  </div>
                </div>

                <!-- 抽屉滚动正文 -->
                <div class="flex-1 overflow-y-auto overscroll-contain p-5 space-y-4">
                  <div v-if="detailLoading && !selectedLogDetail" class="flex items-center justify-center py-16 text-sm text-[hsl(var(--muted-foreground))]">
                    <Loader2 class="mr-2 h-4 w-4 animate-spin" />
                    正在加载日志明细...
                  </div>
                  <template v-else-if="selectedLogDetail">
                    <div class="grid grid-cols-2 gap-2.5 sm:grid-cols-3 text-xs">
                      <div class="rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.35)] px-3 py-2">
                        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">模块 / 动作</div>
                        <div class="mt-0.5 font-medium truncate">
                          {{ moduleLabel(selectedLogDetail.module) }} · {{ actionLabel(selectedLogDetail.action) }}
                        </div>
                      </div>
                      <div class="rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.35)] px-3 py-2">
                        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">耗时</div>
                        <div class="mt-0.5 font-medium">{{ formatDurationMs(selectedLogDetail.duration_ms) }}</div>
                      </div>
                      <div class="rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.35)] px-3 py-2 col-span-2 sm:col-span-1">
                        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">目标</div>
                        <div class="mt-0.5 font-medium truncate" :title="logTargetText(selectedLogDetail.target_name)">
                          {{ logTargetText(selectedLogDetail.target_name) || selectedLogDetail.target_id || '-' }}
                        </div>
                      </div>
                    </div>

                    <div class="space-y-1.5">
                      <div class="text-xs font-semibold text-[hsl(var(--foreground))]">摘要</div>
                      <div class="rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.3)] p-3 text-xs leading-relaxed break-words">
                        {{ logTargetText(selectedLogDetail.summary) || '无摘要' }}
                      </div>
                    </div>

                    <div v-if="selectedLogDetail.entries?.length" class="space-y-1.5">
                      <div class="flex items-center justify-between text-xs font-semibold text-[hsl(var(--foreground))]">
                        <span>执行日志条目</span>
                        <span class="font-normal text-[11px] text-[hsl(var(--muted-foreground))]">共 {{ selectedLogDetail.entries.length }} 条</span>
                      </div>
                      <div class="max-h-72 overflow-y-auto overscroll-contain rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.4)] p-3 font-mono text-[11px] leading-relaxed space-y-1">
                        <div v-for="e in selectedLogDetail.entries" :key="e.id" class="break-all">
                          <span class="font-semibold" :class="logEntryLevelClass(e.level)">[{{ logEntryLevelLabel(e.level) }}]</span>
                          {{ e.message }}
                        </div>
                      </div>
                    </div>

                    <div v-if="selectedLogDetail.detail" class="space-y-1.5">
                      <div class="text-xs font-semibold text-[hsl(var(--foreground))]">结构化明细（JSON）</div>
                      <pre class="max-h-[45dvh] overflow-auto overscroll-contain rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.4)] p-3 font-mono text-[11px] leading-relaxed whitespace-pre-wrap break-all">{{
                        JSON.stringify(selectedLogDetail.detail, null, 2)
                      }}</pre>
                    </div>
                  </template>
                </div>
              </BaseModal>
      </div>

      <!-- ================= Tab 2: 调度管理（全局自动调度总闸 + 24h 日历） ================= -->
      <div v-if="activeTab === 'scheduler'" class="space-y-4">
        <div
          v-if="quotaStatus"
          class="rounded-2xl border px-4 py-3 space-y-1.5"
          :class="
            quotaStatus.config.scheduler_paused
              ? 'border-amber-500/40 bg-amber-500/10 text-amber-700 dark:text-amber-300'
              : 'border-emerald-500/35 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300'
          "
        >
          <div class="flex flex-wrap items-center justify-between gap-3">
            <div class="flex items-center gap-2.5 text-sm font-medium">
              <PauseCircle v-if="quotaStatus.config.scheduler_paused" class="h-5 w-5 shrink-0" />
              <PlayCircle v-else class="h-5 w-5 shrink-0" />
              <span>
                {{
                  quotaStatus.config.scheduler_paused
                    ? `全局后台自动调度已暂停（${quotaStatus.config.pause_reason || '手动暂停'}）`
                    : '全局后台自动调度运行中'
                }}
              </span>
            </div>
            <div class="flex items-center gap-2">
              <Button size="sm" variant="ghost" class="h-8 px-2.5 text-xs" :disabled="schedulerRefreshing" @click="refreshSchedulerTab">
                <RefreshCw class="mr-1 h-3.5 w-3.5" :class="{ 'animate-spin': schedulerRefreshing }" />
                刷新
              </Button>
              <Button v-if="canWriteTask" size="sm" :variant="quotaStatus.config.scheduler_paused ? 'default' : 'outline'" @click="handleTogglePause">
                {{ quotaStatus.config.scheduler_paused ? '恢复全局调度' : '一键暂停调度' }}
              </Button>
            </div>
          </div>
          <div class="space-y-0.5 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
            <p>
              <strong class="text-[hsl(var(--foreground)/0.85)]">暂停范围：</strong>
              仅挂起后台自动定时与轮询任务（追剧转存、监控整理、自动订阅/磁力离线、115 增量与实时删源、每日 STRM 对账、探活签到、CAS 补漏、TMDB 缓存/周报与定时插件）。
            </p>
            <p>
              <strong class="text-[hsl(var(--foreground)/0.85)]">不受影响：</strong>
              Emby / Jellyfin 302 播放与所有手动「立即执行」照常可用；各网盘并发与限速由各自同步/账号参数及风控冷却自动控制。
            </p>
          </div>
        </div>

        <SchedulerCalendarSection ref="schedulerCalendarRef" hide-refresh />
      </div>

      <!-- ================= Tab 3: 自检与探针 ================= -->
      <div v-if="activeTab === 'probes'" class="space-y-5">
        <SelfcheckCard :can-write="canWriteTask" />
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div>
            <div class="text-sm font-semibold">
              依赖连通性探针：
              <span
                :class="
                  probesOk && probes.every((p) => p.ok) ? 'text-emerald-500' : 'text-amber-500'
                "
              >
                {{
                  probesOk && probes.every((p) => p.ok)
                    ? '全部健康'
                    : `存在 ${probes.filter((p) => !p.ok).length || 1} 项异常`
                }}
              </span>
            </div>
            <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
              实时检测数据库、网盘网关、TMDB、媒体服务器与内部调度器连通性；点击「重新探测」会绕过缓存强制实测各项延迟。
            </p>
          </div>
          <Button size="sm" variant="outline" :disabled="probesLoading" @click="loadProbesAndMetrics(true)">
            <RefreshCw class="mr-1 h-3.5 w-3.5" :class="probesLoading ? 'animate-spin' : ''" />
            重新探测
          </Button>
        </div>

        <div class="grid grid-cols-1 gap-3 md:grid-cols-2 lg:grid-cols-3">
          <div v-for="p in probes" :key="p.key" class="mp-card p-4 space-y-1.5">
            <div class="flex items-center justify-between">
              <span class="text-sm font-semibold">{{ p.label }}</span>
              <CheckCircle2 v-if="p.ok" class="h-4 w-4 text-emerald-500" />
              <XCircle v-else class="h-4 w-4 text-rose-500" />
            </div>
            <div class="text-xs text-[hsl(var(--muted-foreground))]">{{ p.message }}</div>
            <div class="flex items-center justify-between gap-2 pt-0.5">
              <div class="text-[11px] text-[hsl(var(--muted-foreground))]">延迟：{{ p.latency_ms }} 毫秒</div>
              <button
                v-if="p.fix_route"
                type="button"
                class="text-[11px] font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
                @click="router.push(p.fix_route)"
              >
                {{ p.fix_label || '去修复' }} →
              </button>
            </div>
          </div>
        </div>

        <div class="mp-card overflow-hidden">
          <button
            type="button"
            class="flex w-full items-center justify-between gap-3 px-4 py-3 text-left transition hover:bg-[hsl(var(--muted)/0.3)] cursor-pointer"
            @click="prometheusExpanded = !prometheusExpanded"
          >
            <div class="flex items-center gap-2 text-xs">
              <Activity class="h-4 w-4 text-[hsl(var(--primary))]" />
              <span class="font-semibold text-[hsl(var(--foreground))]">Prometheus 监控指标（/api/metrics/prometheus）</span>
              <span class="text-[hsl(var(--muted-foreground))]">供 Grafana / Prometheus 抓取</span>
            </div>
            <ChevronDown class="h-4 w-4 shrink-0 text-[hsl(var(--muted-foreground))] transition-transform" :class="prometheusExpanded ? 'rotate-180' : ''" />
          </button>
          <div v-if="prometheusExpanded" class="border-t border-[hsl(var(--border)/0.6)] p-4">
            <pre class="max-h-72 overflow-auto rounded-xl bg-[hsl(var(--muted)/0.45)] p-3 font-mono text-[11px] leading-relaxed">{{
              prometheusText || '# 暂无指标输出'
            }}</pre>
          </div>
        </div>
      </div>

      <!-- ================= Tab 4: 诊断与写锁 ================= -->
      <div v-if="activeTab === 'diagnostics'">
        <DiagnosticsSection />
      </div>

      <!-- ================= Tab 5: 缓存与数据库维护 ================= -->
      <div v-if="activeTab === 'cache'" class="space-y-6">
        <RuntimeMemoryProfileCard />
        <CacheSection />
      </div>

      <!-- ================= Tab 6: 备份与安全 ================= -->
      <div v-if="activeTab === 'backup'" class="space-y-6">
        <CredentialsHealthCard :can-write="canWriteUser" />
        <BackupScheduleCard :can-write-task="canWriteTask" :can-write-user="canWriteUser" />
        <SettingCard title="一键备份与恢复" description="手动快照默认不含密钥，只能用于恢复配置。" :icon="Archive">
          <div v-if="canWriteUser" class="space-y-1 text-xs">
            <label class="inline-flex items-center gap-2">
              <input v-model="manualIncludeSecrets" type="checkbox" class="rounded" :disabled="creatingBackup" />
              本次附带网盘和系统密钥（用于整机迁移与恢复）
            </label>
            <p v-if="manualIncludeSecrets" role="alert" class="text-amber-700 dark:text-amber-400">
              备份包将包含网盘和系统密钥，打开时无需密码。请妥善保管，切勿外传。
            </p>
          </div>
          <div class="flex flex-wrap items-center gap-2.5">
            <Input v-model="backupTag" placeholder="可选标签（如升级前）" class="h-9 w-56 text-xs" />
            <Button size="sm" :disabled="!canWriteUser || creatingBackup" @click="handleCreateBackup">
              <Archive class="mr-1 h-3.5 w-3.5" />
              {{ creatingBackup ? '打包中...' : '立即创建快照' }}
            </Button>
            <Button
              v-if="canWriteUser"
              size="sm"
              variant="outline"
              :disabled="uploadingBackup"
              @click="triggerUploadBackupZip"
            >
              <Loader2 v-if="uploadingBackup" class="mr-1 h-3.5 w-3.5 animate-spin" />
              <Upload v-else class="mr-1 h-3.5 w-3.5" />
              {{ uploadingBackup ? '上传校验中...' : '上传本地 .zip 快照' }}
            </Button>
            <input
              ref="backupZipInputRef"
              type="file"
              accept=".zip,application/zip"
              class="hidden"
              @change="handleBackupZipSelected"
            />
            <Button size="sm" variant="outline" :disabled="backupLoading" @click="loadBackupAndSecurity">刷新列表</Button>
          </div>

          <div v-if="!backups.length" class="py-4 text-xs text-[hsl(var(--muted-foreground))]">暂无本地备份快照</div>
          <div v-else class="divide-y divide-[hsl(var(--border)/0.5)]">
            <div v-for="b in backups" :key="b.filename" class="flex flex-wrap items-center justify-between gap-2 py-2.5 text-xs">
              <div class="min-w-0">
                <div class="flex flex-wrap items-center gap-1.5 font-medium">
                  <span>{{ b.filename }}</span>
                  <span
                    v-if="(b.files || []).includes('database.sqlite3')"
                    class="rounded-full bg-emerald-500/15 px-2 py-0.5 text-[10px] font-semibold text-emerald-600 dark:text-emerald-400"
                  >
                    含整库快照
                  </span>
                  <span
                    v-else
                    class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[10px] font-semibold text-amber-600 dark:text-amber-400"
                  >
                    仅配置
                  </span>
                </div>
                <div class="text-[hsl(var(--muted-foreground))]">{{ formatBytes(b.size_bytes) }} · {{ formatTime(b.created_at) }}</div>
              </div>
              <div class="flex flex-wrap items-center gap-1.5">
                <Button v-if="canWriteUser" size="sm" variant="outline" @click="handleDownloadBackup(b.filename)">
                  <Download class="mr-1 h-3.5 w-3.5" /> 下载
                </Button>
                <Button v-if="canWriteUser" size="sm" variant="outline" @click="handleRestoreBackup(b.filename, true, 'config_only')">预检</Button>
                <Button v-if="canWriteUser" size="sm" variant="outline" @click="handleRestoreBackup(b.filename, false, 'config_only')">
                  <RotateCcw class="mr-1 h-3.5 w-3.5" /> 仅恢复配置
                </Button>
                <Button
                  v-if="canWriteUser && (b.files || []).includes('database.sqlite3')"
                  :disabled="backupPreview?.filename === b.filename && !backupPreview.can_full_database_restore"
                  size="sm"
                  variant="destructive"
                  @click="handleRestoreBackup(b.filename, false, 'full_database')"
                >
                  <RotateCcw class="mr-1 h-3.5 w-3.5" /> 整库还原
                </Button>
                <Button v-if="canWriteUser" size="sm" variant="ghost" @click="handleDeleteBackup(b.filename)">
                  <Trash2 class="h-3.5 w-3.5 text-rose-500" />
                </Button>
              </div>
            </div>
          </div>

          <div
            v-if="backupPreview"
            class="mt-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] p-3 text-xs space-y-2"
          >
            <div class="flex items-center justify-between gap-2">
              <div class="font-semibold">
                预检结果：{{ backupPreview.filename }}
                <span class="ml-1.5 font-normal text-[hsl(var(--muted-foreground))]">
                  （{{ restoreScope(backupPreview) }}）
                </span>
              </div>
              <Button size="sm" variant="ghost" @click="backupPreview = null">关闭</Button>
            </div>
            <div v-if="backupPreview.available_modes?.length" class="grid gap-2 sm:grid-cols-2">
              <div
                v-for="opt in backupPreview.available_modes"
                :key="opt.mode"
                class="rounded-lg border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--card))] p-2.5"
              >
                <div class="flex items-center justify-between gap-2 font-medium">
                  <span>{{ opt.label }}</span>
                  <span
                    class="rounded-full px-1.5 py-0.5 text-[10px]"
                    :class="opt.available ? 'bg-emerald-500/15 text-emerald-600' : 'bg-muted text-muted-foreground'"
                  >
                    {{ opt.available ? '可用' : '不可用' }}
                  </span>
                </div>
                <p class="mt-1 text-[11px] text-[hsl(var(--muted-foreground))]">{{ opt.scope }}</p>
              </div>
            </div>
            <div v-if="backupPreview.database_summary?.tables" class="flex flex-wrap gap-2 text-[11px] text-[hsl(var(--muted-foreground))]">
              <span class="font-medium text-[hsl(var(--foreground))]">
                SQLite 快照校验：{{ backupPreview.database_summary.integrity_ok ? '通过' : '失败' }}
              </span>
              <span v-for="(cnt, tbl) in backupPreview.database_summary.tables" :key="tbl" class="rounded bg-[hsl(var(--card))] px-1.5 py-0.5">
                {{ tbl }}: {{ cnt }}
              </span>
            </div>
          </div>
        </SettingCard>

        <SettingCard title="配置导出与导入" description="脱敏导出或导入系统、302 播放与调度配置，支持直接下载/上传 .json 文件并先预览差异再应用，避免误覆盖" :icon="FileCode2">
          <div class="flex flex-wrap gap-2">
            <Button size="sm" variant="outline" @click="handleExportConfig(false)">
              <FileCode2 class="mr-1 h-3.5 w-3.5" /> 读取到文本框
            </Button>
            <Button size="sm" variant="outline" @click="handleExportConfig(true)">
              <Download class="mr-1 h-3.5 w-3.5" /> 下载 .json 文件
            </Button>
            <Button v-if="canWriteUser" size="sm" variant="outline" @click="triggerSelectConfigJson">
              <Upload class="mr-1 h-3.5 w-3.5" /> 选择 .json 文件导入
            </Button>
            <input
              ref="configJsonInputRef"
              type="file"
              accept=".json,application/json"
              class="hidden"
              @change="handleConfigJsonSelected"
            />
            <Button v-if="canWriteUser" size="sm" variant="outline" @click="handleImportConfig(true)">
              预览差异（不修改）
            </Button>
            <Button v-if="canWriteUser" size="sm" @click="handleImportConfig(false)">应用导入配置</Button>
          </div>
          <textarea
            v-model="configJsonText"
            rows="7"
            placeholder="点击上方「读取到文本框」/「选择 .json 文件导入」，或直接粘贴配置 JSON..."
            class="w-full rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] p-3 font-mono text-xs"
          />
          <pre v-if="configDiffPreview" class="max-h-48 overflow-auto rounded-xl bg-[hsl(var(--muted)/0.45)] p-3 font-mono text-[11px]">{{
            configDiffPreview
          }}</pre>
        </SettingCard>

        <SettingCard title="安全状态与活跃登录会话" description="查看业务凭据静态加密状态，并可随时踢下线异常设备" :icon="ShieldCheck">
          <div v-if="securityStatus" class="grid grid-cols-2 gap-3 sm:grid-cols-4 text-xs">
            <div class="rounded-xl bg-[hsl(var(--muted)/0.4)] p-3">
              <div class="text-[hsl(var(--muted-foreground))]">凭据静态加密</div>
              <div class="mt-1 font-semibold" :class="securityStatus.fernet_enabled ? 'text-emerald-500' : 'text-amber-500'">
                {{ securityStatus.fernet_enabled ? '静态加密已启用' : '未启用' }}
              </div>
            </div>
            <div class="rounded-xl bg-[hsl(var(--muted)/0.4)] p-3">
              <div class="text-[hsl(var(--muted-foreground))]">受保护凭据数</div>
              <div class="mt-1 font-semibold">{{ securityStatus.encrypted_credentials_count }}</div>
            </div>
            <div class="rounded-xl bg-[hsl(var(--muted)/0.4)] p-3">
              <div class="text-[hsl(var(--muted-foreground))]">全站活跃会话</div>
              <div class="mt-1 font-semibold">{{ securityStatus.active_sessions_count }}</div>
            </div>
            <div class="rounded-xl bg-[hsl(var(--muted)/0.4)] p-3">
              <div class="text-[hsl(var(--muted-foreground))]">公开文档开关</div>
              <div class="mt-1 font-semibold">{{ securityStatus.expose_api_docs ? '已开放' : '仅管理员受保护' }}</div>
            </div>
          </div>

          <div class="flex items-center justify-between pt-2">
            <div class="text-xs font-medium">当前账号活跃会话（{{ sessions.length }}）</div>
            <Button size="sm" variant="outline" @click="handleRevokeOthers">注销其他全部设备</Button>
          </div>
          <div v-if="sessions.length" class="divide-y divide-[hsl(var(--border)/0.45)] text-xs">
            <div v-for="s in sessions" :key="s.id" class="flex items-center justify-between gap-3 py-2">
              <div class="min-w-0">
                <div class="font-medium">
                  {{ maskSessionIp(s.ip) }} · 会话 #{{ s.id }}
                  <span v-if="s.is_current" class="ml-1.5 rounded-full bg-emerald-500/15 px-2 py-0.5 text-[10px] text-emerald-500">当前设备</span>
                </div>
                <div class="my-0.5 text-[11px] tabular-nums text-muted-foreground">
                  最近使用 {{ formatTime(s.last_used_at) }} · 创建 {{ formatTime(s.created_at) }}
                </div>
                <div class="truncate text-[11px] text-[hsl(var(--muted-foreground))]">{{ s.user_agent || '-' }}</div>
              </div>
              <Button v-if="!s.is_current" size="sm" variant="ghost" @click="handleRevokeSession(s.id)">踢下线</Button>
            </div>
          </div>
        </SettingCard>
      </div>
      </div>
      </SettingsSubRail>
      </PageFrame>
    </div>
  </div>
</template>

<style scoped>
.log-drawer-enter-active,
.log-drawer-leave-active {
  transition: opacity 0.2s ease;
}
.log-drawer-enter-active .log-drawer-panel,
.log-drawer-leave-active .log-drawer-panel {
  transition: transform 0.24s cubic-bezier(0.22, 1, 0.36, 1);
}
.log-drawer-enter-from,
.log-drawer-leave-to {
  opacity: 0;
}
.log-drawer-enter-from .log-drawer-panel,
.log-drawer-leave-to .log-drawer-panel {
  transform: translateX(100%);
}
</style>
