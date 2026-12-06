<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  Activity,
  Archive,
  CalendarClock,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  Copy,
  Database,
  Download,
  FileCode2,
  Gauge,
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
  updateQuotaConfig,
  type AuthSessionItem,
  type BackupRestoreMode,
  type BackupRestoreResult,
  type BackupSnapshotItem,
  type HealthProbeItem,
  type OperationLogDetail,
  type OperationLogItem,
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
import SelfcheckCard from '@/components/business/ops/SelfcheckCard.vue'
import SchedulerCalendarSection from '@/components/business/ops/SchedulerCalendarSection.vue'
import AuditLogSection from '@/components/business/settings/AuditLogSection.vue'
import CacheSection from '@/components/business/settings/CacheSection.vue'
import CredentialsHealthCard from '@/components/business/settings/CredentialsHealthCard.vue'
import Dl302Section from '@/components/business/settings/Dl302Section.vue'
import DiagnosticsSection from '@/components/business/settings/system/DiagnosticsSection.vue'
import { useToast } from '@/composables/useToast'
import { TASK_WRITE, USER_WRITE } from '@/constants/permissions'
import { formatBytes } from '@/lib/capacity'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatTime } from '@/lib/monitorOrganize'
import { useAuthStore } from '@/stores/auth'

const auth = useAuthStore()
const route = useRoute()
const router = useRouter()
const { toast } = useToast()
const canWriteTask = computed(() => auth.permissions.includes(TASK_WRITE))
const canWriteUser = computed(() => auth.permissions.includes(USER_WRITE))

type OpsTab = 'logs' | 'playback' | 'scheduler' | 'probes' | 'backup'
type LogsSubTab = 'ops' | 'audit'
type SchedulerSubTab = 'calendar' | 'quota'
type ProbesSubTab = 'health' | 'diagnostics'
type BackupSubTab = 'snapshots' | 'cache'
const activeTab = ref<OpsTab>('logs')
const logsSubTab = ref<LogsSubTab>('ops')
const schedulerSubTab = ref<SchedulerSubTab>('calendar')
const probesSubTab = ref<ProbesSubTab>('health')
const backupSubTab = ref<BackupSubTab>('snapshots')

const TABS: SettingsSubRailItem[] = [
  { key: 'logs', label: '日志中心', description: '模块运行日志与系统审计日志', icon: ScrollText },
  { key: 'playback', label: '播放记录', description: '播放质量与 302 会话遥测分析', icon: PlayCircle },
  { key: 'scheduler', label: '调度管理', description: '全局定时任务日历与冲突视图', icon: CalendarClock },
  { key: 'probes', label: '探针与诊断', description: '系统健康探针与诊断包导出', icon: Activity },
  { key: 'backup', label: '维护与备份', description: '缓存维护、数据备份与快照', icon: Archive },
]

// ---------------- Tab 1: Operation Logs ----------------
const logsLoading = ref(false)
const logsList = ref<OperationLogItem[]>([])
const logsTotal = ref(0)
const logsModules = ref<string[]>([])
const logsSummary = ref<OperationLogSummaryResult | null>(null)
const selectedLogDetail = ref<OperationLogDetail | null>(null)
const detailDrawerOpen = ref(false)
const detailLoading = ref(false)
const activeLogId = ref<number | null>(null)
const runningItems = ref<RunningOperationItem[]>([])
const runningCount = ref(0)
const runningAsOf = ref<string | null>(null)
let runningPollTimer: ReturnType<typeof setInterval> | null = null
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
    if (msg) return msg
    if (total > 0) return `${done}/${total}`
    return item.progress_text || ''
  }
  return String(p || item.progress_text || '').trim()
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
  if (v < 1000) return `${v} ms`
  const sec = v / 1000
  if (sec < 60) return `${sec.toFixed(1)} s`
  const min = Math.floor(sec / 60)
  const rem = Math.round(sec % 60)
  return `${min}m ${rem}s`
}

function statusLabel(st: string) {
  if (st === 'success') return '成功'
  if (st === 'failed' || st === 'error') return '失败'
  if (st === 'partial') return '部分成功'
  if (st === 'skipped') return '跳过'
  if (st === 'stopped') return '停止'
  if (st === 'running') return '进行中'
  return st
}

const MODULE_LABELS: Record<string, string> = {
  drama: '追剧转存',
  sync: '网盘同步',
  monitor_organize: '监控整理',
  workflow: '工作流编排',
  dl302_strm: 'STRM 生成',
  dl302_cas: 'CAS 生成',
  strm_scrape: 'NFO 刮削',
  lsdir_cache: '目录缓存',
  subscription: '豆瓣/MP 订阅',
  hdhive: 'HDHive',
  notify: '消息通知',
  playback_ingest: '播放日志采集',
  backup: '备份恢复',
  strm_health: 'STRM 死链巡检',
  strm_rewrite: 'STRM 改址',
  strm_sync: 'STRM 同步',
  organize_redundant: '冗余区整理',
  library_repair: '库内重整',
  drive_account: '网盘账号',
  drama_auto_search: '任务自动追更',
  keyword_sub: '关键词订阅',
  rss_sub: 'RSS 订阅',
  tmdb_sub: 'TMDB 榜单订阅',
  offline: '离线监控',
  outbound: '出站代理',
  scheduler: '定时调度',
}

function moduleLabel(mod: string) {
  return MODULE_LABELS[mod] || mod
}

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
}

function syncRunningPoll() {
  stopRunningPoll()
  if (activeTab.value === 'logs' && logFilters.status === 'running') {
    runningPollTimer = setInterval(() => {
      void loadRunningOnly()
    }, 5000)
  }
}

async function loadRunningOnly() {
  try {
    const runRes = await fetchRunningOperations()
    runningItems.value = runRes.items || []
    runningCount.value = Number(runRes.running_count || 0)
    runningAsOf.value = runRes.as_of || null
  } catch {
    // 轮询静默忽略瞬时网络波动
  }
}

async function loadLogs() {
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
      logsSummary.value = sumRes
      runningItems.value = runRes.items || []
      runningCount.value = Number(runRes.running_count || 0)
      runningAsOf.value = runRes.as_of || null
    }
  } catch (err) {
    toast.error(extractErrorMessage(err, '加载运行日志失败'))
  } finally {
    logsLoading.value = false
    syncRunningPoll()
  }
}

function selectRunningFilter() {
  logFilters.status = logFilters.status === 'running' ? '' : 'running'
  logFilters.page = 1
  void loadLogs()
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
  try {
    await navigator.clipboard.writeText(text)
    toast.success('已复制日志明细 JSON')
  } catch {
    toast.error('复制失败，请手动选中复制')
  }
}

function logEntryLevelClass(level: string) {
  const lv = String(level || '').toLowerCase()
  if (lv === 'error' || lv === 'fatal') return 'text-rose-500'
  if (lv === 'warn' || lv === 'warning') return 'text-amber-500'
  return 'text-sky-500'
}

function handleDrawerKeydown(ev: KeyboardEvent) {
  if (!detailDrawerOpen.value) return
  if (ev.key === 'Escape') {
    ev.preventDefault()
    closeLogDrawer()
  }
}

watch(detailDrawerOpen, (open) => {
  document.body.style.overflow = open ? 'hidden' : ''
})

async function handlePurgeLogs() {
  try {
    const res = await purgeOperationLogs(30)
    toast.success(`已清理 ${res.deleted} 条超过 30 天的日志`)
    await loadLogs()
  } catch (err) {
    toast.error(extractErrorMessage(err, '清理失败'))
  }
}

// ---------------- Tab 2: Quota & Scheduler ----------------
const quotaLoading = ref(false)
const quotaSaving = ref(false)
const quotaStatus = ref<QuotaRuntimeStatus | null>(null)
const quotaForm = reactive({
  global_max_concurrency: 4,
  per_account_max_concurrency: 2,
  per_account_qps: 3.0,
  pause_reason: '',
})

async function loadQuota() {
  quotaLoading.value = true
  try {
    const res = await fetchQuotaStatus()
    quotaStatus.value = res
    quotaForm.global_max_concurrency = res.config.global_max_concurrency
    quotaForm.per_account_max_concurrency = res.config.per_account_max_concurrency
    quotaForm.per_account_qps = res.config.per_account_qps
    quotaForm.pause_reason = res.config.pause_reason || ''
  } catch (err) {
    toast.error(extractErrorMessage(err, '加载配额状态失败'))
  } finally {
    quotaLoading.value = false
  }
}

async function handleSaveQuota() {
  quotaSaving.value = true
  try {
    await updateQuotaConfig({
      global_max_concurrency: Number(quotaForm.global_max_concurrency),
      per_account_max_concurrency: Number(quotaForm.per_account_max_concurrency),
      per_account_qps: Number(quotaForm.per_account_qps),
    })
    toast.success('配额配置已保存')
    await loadQuota()
  } catch (err) {
    toast.error(extractErrorMessage(err, '保存失败'))
  } finally {
    quotaSaving.value = false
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
const backups = ref<BackupSnapshotItem[]>([])
const securityStatus = ref<SecurityStatusResult | null>(null)
const sessions = ref<AuthSessionItem[]>([])
const configJsonText = ref('')
const configDiffPreview = ref<string>('')
const backupTag = ref('')

async function loadBackupAndSecurity() {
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
  creatingBackup.value = true
  try {
    const res = await createBackupSnapshot({ tag: backupTag.value.trim() || undefined, include_secrets: true })
    toast.success('备份快照创建成功', { description: res.filename })
    backupTag.value = ''
    await loadBackupAndSecurity()
  } catch (err) {
    toast.error(extractErrorMessage(err, '创建备份失败'))
  } finally {
    creatingBackup.value = false
  }
}

const backupPreview = ref<BackupRestoreResult | null>(null)

async function handleRestoreBackup(filename: string, dryRun: boolean, mode: BackupRestoreMode = 'config_only') {
  if (!dryRun && mode === 'full_database') {
    const ok = window.confirm(
      `确认对「${filename}」执行【整库快照恢复】？\n\n这会用备份中的 SQLite 数据库完整覆盖当前的追剧任务、网盘账号、订阅、日志与播放记录（恢复前会自动留存一份 pre-restore 安全快照）。`,
    )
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
          ? `${res.has_database_snapshot ? '含整库 SQLite 快照 + 声明式配置' : '仅含声明式配置'}（共 ${res.files?.length || 0} 项校验通过）`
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
  try {
    await deleteBackupSnapshot(filename)
    toast.success(`已删除备份 ${filename}`)
    await loadBackupAndSecurity()
  } catch (err) {
    toast.error(extractErrorMessage(err, '删除失败'))
  }
}

async function handleExportConfig() {
  try {
    const cfg = await exportDeclarativeConfig()
    configJsonText.value = JSON.stringify(cfg, null, 2)
    toast.success('已导出声明式配置（敏感凭据已自动脱敏）')
  } catch (err) {
    toast.error(extractErrorMessage(err, '导出配置失败'))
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
  try {
    const res = await revokeOtherAuthSessions()
    toast.success(`已注销 ${res.revoked} 个其他设备会话`)
    await loadBackupAndSecurity()
  } catch (err) {
    toast.error(extractErrorMessage(err, '操作失败'))
  }
}

function switchTab(tab: OpsTab) {
  if (tab !== 'logs' && detailDrawerOpen.value) {
    closeLogDrawer()
  }
  activeTab.value = tab
  stopRunningPoll()
  if (tab === 'logs' && logsSubTab.value === 'ops') loadLogs()
  else if (tab === 'scheduler') loadQuota()
  else if (tab === 'probes' && probesSubTab.value === 'health') loadProbesAndMetrics()
  else if (tab === 'backup' && backupSubTab.value === 'snapshots') loadBackupAndSecurity()
}

function selectLogsSubTab(sub: LogsSubTab) {
  if (sub !== 'ops' && detailDrawerOpen.value) {
    closeLogDrawer()
  }
  logsSubTab.value = sub
  if (sub === 'ops') loadLogs()
  else stopRunningPoll()
}

function selectSchedulerSubTab(sub: SchedulerSubTab) {
  schedulerSubTab.value = sub
  if (sub === 'quota') loadQuota()
}

function selectProbesSubTab(sub: ProbesSubTab) {
  probesSubTab.value = sub
  if (sub === 'health') loadProbesAndMetrics()
}

function selectBackupSubTab(sub: BackupSubTab) {
  backupSubTab.value = sub
  if (sub === 'snapshots') loadBackupAndSecurity()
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
    if (t === 'audit') {
      activeTab.value = 'logs'
      logsSubTab.value = 'audit'
    } else if (t === 'logs') {
      activeTab.value = 'logs'
      logsSubTab.value = String(q.sub || '') === 'audit' ? 'audit' : 'ops'
    } else if (t === 'calendar') {
      activeTab.value = 'scheduler'
      schedulerSubTab.value = 'calendar'
    } else if (t === 'quota') {
      activeTab.value = 'scheduler'
      schedulerSubTab.value = 'quota'
    } else if (t === 'scheduler') {
      activeTab.value = 'scheduler'
      schedulerSubTab.value = String(q.sub || '') === 'quota' ? 'quota' : 'calendar'
    } else if (t === 'diagnostics') {
      activeTab.value = 'probes'
      probesSubTab.value = 'diagnostics'
    } else if (t === 'probes') {
      activeTab.value = 'probes'
      probesSubTab.value = String(q.sub || '') === 'diagnostics' ? 'diagnostics' : 'health'
    } else if (t === 'cache' || t === 'maintenance') {
      activeTab.value = 'backup'
      backupSubTab.value = 'cache'
    } else if (t === 'backup') {
      activeTab.value = 'backup'
      backupSubTab.value = String(q.sub || '') === 'cache' ? 'cache' : 'snapshots'
    } else if (t === 'playback') {
      activeTab.value = t
    }
  }
}

function quickSelectModule(mod: string, status = '') {
  logFilters.module = mod
  logFilters.status = status
  logFilters.target_id = ''
  logFilters.action = ''
  logFilters.page = 1
  void loadLogs()
}

function clearTargetFilter() {
  logFilters.target_id = ''
  logFilters.q = ''
  logFilters.page = 1
  void loadLogs()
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
    const prevProbesSub = probesSubTab.value
    const prevBackupSub = backupSubTab.value
    applyRouteQueryFilters()
    void maybeAutoAckFromRoute()
    if (activeTab.value !== prevTab) {
      switchTab(activeTab.value)
    } else if (activeTab.value === 'logs' && logsSubTab.value === 'ops') {
      loadLogs()
    } else if (activeTab.value === 'probes' && probesSubTab.value !== prevProbesSub && probesSubTab.value === 'health') {
      loadProbesAndMetrics()
    } else if (activeTab.value === 'backup' && backupSubTab.value !== prevBackupSub && backupSubTab.value === 'snapshots') {
      loadBackupAndSecurity()
    }
  },
)

onMounted(() => {
  applyRouteQueryFilters()
  void maybeAutoAckFromRoute()
  switchTab(activeTab.value)
  window.addEventListener('keydown', handleDrawerKeydown)
})

onBeforeUnmount(() => {
  stopRunningPoll()
  window.removeEventListener('keydown', handleDrawerKeydown)
  document.body.style.overflow = ''
})
</script>

<template>
  <div class="space-y-6">
    <PageHeader
      title="运维与日志中心"
      subtitle="统一汇集运行日志、播放记录、调度日历、健康探针与诊断包、缓存维护、备份快照与审计日志。"
      :icon="ScrollText"
    />

    <div class="mx-auto max-w-7xl px-4 pb-8 sm:px-6">
      <PageFrame>
      <SettingsSubRail
        :items="TABS"
        :model-value="activeTab"
        :top-divider="false"
        aria-label="运维与日志导航"
        @update:model-value="switchTab($event as OpsTab)"
      >
      <div class="space-y-6">
      <!-- ================= Tab: 播放记录与质量分析（原「播放与 302 → 播放分析」归位） ================= -->
      <div v-if="activeTab === 'playback'">
        <Dl302Section mode="analytics" />
      </div>

      <!-- ================= Tab 1: 日志中心（运行日志 + 审计日志） ================= -->
      <div v-if="activeTab === 'logs'" class="space-y-5">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="inline-flex items-center gap-1 rounded-full bg-[hsl(var(--muted)/0.75)] p-1 text-xs">
            <button
              type="button"
              class="inline-flex items-center gap-1.5 rounded-full px-3.5 py-1.5 font-medium transition cursor-pointer"
              :class="
                logsSubTab === 'ops'
                  ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs'
                  : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
              "
              @click="selectLogsSubTab('ops')"
            >
              <ScrollText class="h-3.5 w-3.5" />
              模块运行日志
            </button>
            <button
              type="button"
              class="inline-flex items-center gap-1.5 rounded-full px-3.5 py-1.5 font-medium transition cursor-pointer"
              :class="
                logsSubTab === 'audit'
                  ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs'
                  : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
              "
              @click="selectLogsSubTab('audit')"
            >
              <ShieldCheck class="h-3.5 w-3.5" />
              系统审计日志
            </button>
          </div>
        </div>

        <AuditLogSection v-if="logsSubTab === 'audit'" />

        <template v-else>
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
                { key: 'all', label: '全部日志', mod: '', st: '' },
                { key: 'drive', label: '💽 网盘账号', mod: 'drive_account', st: '' },
                { key: 'organize', label: '📂 监控整理', mod: 'monitor_organize', st: '' },
                { key: 'notify', label: '🔔 通知推送', mod: 'notify', st: '' },
                { key: 'failed', label: '⚠️ 仅看失败', mod: logFilters.module, st: 'failed' },
              ]"
              :key="pill.key"
              type="button"
              class="rounded-full border px-3 py-1 transition-colors cursor-pointer"
              :class="
                (pill.key === 'failed'
                  ? logFilters.status === 'failed'
                  : logFilters.module === pill.mod && logFilters.status === pill.st)
                  ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.14)] font-medium text-[hsl(var(--primary))]'
                  : 'border-[hsl(var(--border))] bg-[hsl(var(--background))] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
              "
              @click="quickSelectModule(pill.mod, pill.st)"
            >
              {{ pill.label }}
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
              @change="logFilters.page = 1; loadLogs()"
            >
              <option value="">全部模块</option>
              <option v-for="m in logsModules" :key="m" :value="m">{{ moduleLabel(m) }}</option>
            </select>
            <select
              v-model="logFilters.status"
              class="h-9 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-3 text-xs text-[hsl(var(--foreground))]"
              @change="logFilters.page = 1; loadLogs()"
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
              @keyup.enter="logFilters.page = 1; loadLogs()"
            />
            <Button size="sm" variant="outline" :disabled="logsLoading" @click="loadLogs">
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
                      {{ item.module_label || moduleLabel(item.module) }}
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
                      <span class="truncate">{{ item.stage || item.action }}<span v-if="formatRunningProgressText(item)"> · {{ formatRunningProgressText(item) }}</span></span>
                      <span v-if="getRunningProgressPercent(item) !== null" class="shrink-0 text-[11px] font-medium text-indigo-400">
                        {{ getRunningProgressPercent(item) }}%
                      </span>
                    </div>
                    <div v-if="getRunningProgressPercent(item) !== null" class="h-1.5 w-full overflow-hidden rounded-full bg-[hsl(var(--muted)/0.6)]">
                      <div class="h-full rounded-full bg-indigo-500 transition-all duration-300" :style="{ width: `${getRunningProgressPercent(item)}%` }" />
                    </div>
                  </div>
                  <div class="text-[11px] text-[hsl(var(--muted-foreground))]">来源：{{ item.source }}</div>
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
                    <td class="whitespace-nowrap py-2.5 pr-3 font-medium">{{ item.module_label || moduleLabel(item.module) }}</td>
                    <td class="max-w-xs truncate py-2.5 pr-3" :title="item.name">{{ item.name }}</td>
                    <td class="py-2.5 pr-3 text-[hsl(var(--muted-foreground))]">
                      <div class="space-y-1 min-w-[180px]">
                        <div class="flex items-center justify-between gap-2 text-xs">
                          <span class="truncate">{{ item.stage || item.action }}<span v-if="formatRunningProgressText(item)"> · {{ formatRunningProgressText(item) }}</span></span>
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
                    <td class="whitespace-nowrap py-2.5 pr-3 text-[hsl(var(--muted-foreground))]">{{ item.source }}</td>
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
                      <span class="truncate text-[11px] text-[hsl(var(--muted-foreground))]">· {{ item.action }}</span>
                    </div>
                    <span class="inline-flex shrink-0 rounded-full border px-2 py-0.5 text-[11px] font-medium" :class="statusBadgeClass(item.status)">
                      {{ statusLabel(item.status) }}
                    </span>
                  </div>
                  <div class="line-clamp-2 break-words text-xs text-[hsl(var(--foreground)/0.9)]">
                    {{ item.summary || item.target_name || '-' }}
                  </div>
                  <div class="flex items-center justify-between gap-2 pt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                    <span>{{ formatTime(item.created_at) }} · {{ item.duration_ms }} ms</span>
                    <span class="font-medium text-[hsl(var(--primary))]">查看明细 ›</span>
                  </div>
                </div>
              </div>

              <!-- Desktop table (>= md) -->
              <div class="hidden overflow-x-auto md:block">
                <table class="mp-table-lg w-full text-left text-xs">
                <thead class="border-b border-[hsl(var(--border)/0.7)] text-[hsl(var(--muted-foreground))]">
                  <tr>
                    <th class="py-2 pr-3">时间</th>
                    <th class="py-2 pr-3">模块</th>
                    <th class="py-2 pr-3">动作</th>
                    <th class="py-2 pr-3">状态</th>
                    <th class="py-2 pr-3">摘要</th>
                    <th class="py-2 pr-3 text-right">耗时</th>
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
                    <td class="whitespace-nowrap py-2.5 pr-3 text-[hsl(var(--muted-foreground))]">{{ formatTime(item.created_at) }}</td>
                    <td class="whitespace-nowrap py-2.5 pr-3 font-medium">{{ moduleLabel(item.module) }}</td>
                    <td class="whitespace-nowrap py-2.5 pr-3 text-[hsl(var(--muted-foreground))]">{{ item.action }}</td>
                    <td class="whitespace-nowrap py-2.5 pr-3">
                      <span class="inline-flex rounded-full border px-2 py-0.5 text-[11px] font-medium" :class="statusBadgeClass(item.status)">
                        {{ statusLabel(item.status) }}
                      </span>
                    </td>
                    <td class="max-w-md truncate py-2.5 pr-3" :title="item.summary || ''">{{ item.summary || item.target_name || '-' }}</td>
                    <td class="whitespace-nowrap py-2.5 pr-3 text-right text-[hsl(var(--muted-foreground))]">{{ item.duration_ms }} ms</td>
                    <td class="whitespace-nowrap py-2.5 text-right">
                      <Button size="sm" variant="ghost" @click.stop="openLogDetail(item)">查看</Button>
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
        <Teleport to="body">
          <Transition name="fade">
            <div
              v-if="detailDrawerOpen"
              class="fixed inset-0 z-[82] flex items-end justify-center p-2 sm:items-center sm:p-5"
              role="dialog"
              aria-modal="true"
              aria-label="运行日志明细"
            >
              <div
                class="absolute inset-0 modal-backdrop transition-opacity"
                @click="closeLogDrawer"
              />
              <aside
                class="modal-surface relative z-10 flex max-h-[91dvh] w-full max-w-3xl flex-col overflow-hidden rounded-[24px] sm:max-h-[88dvh] sm:rounded-[28px]"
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
                      {{ moduleLabel(selectedLogDetail.module) }} / {{ selectedLogDetail.action }} · {{ formatTime(selectedLogDetail.created_at) }}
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
                          {{ moduleLabel(selectedLogDetail.module) }} · {{ selectedLogDetail.action }}
                        </div>
                      </div>
                      <div class="rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.35)] px-3 py-2">
                        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">耗时</div>
                        <div class="mt-0.5 font-medium">{{ formatDurationMs(selectedLogDetail.duration_ms) }}</div>
                      </div>
                      <div class="rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.35)] px-3 py-2 col-span-2 sm:col-span-1">
                        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">目标</div>
                        <div class="mt-0.5 font-medium truncate" :title="selectedLogDetail.target_name || ''">
                          {{ selectedLogDetail.target_name || selectedLogDetail.target_id || '-' }}
                        </div>
                      </div>
                    </div>

                    <div class="space-y-1.5">
                      <div class="text-xs font-semibold text-[hsl(var(--foreground))]">摘要</div>
                      <div class="rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.3)] p-3 text-xs leading-relaxed break-words">
                        {{ selectedLogDetail.summary || '无摘要' }}
                      </div>
                    </div>

                    <div v-if="selectedLogDetail.entries?.length" class="space-y-1.5">
                      <div class="flex items-center justify-between text-xs font-semibold text-[hsl(var(--foreground))]">
                        <span>执行日志条目</span>
                        <span class="font-normal text-[11px] text-[hsl(var(--muted-foreground))]">共 {{ selectedLogDetail.entries.length }} 条</span>
                      </div>
                      <div class="max-h-72 overflow-y-auto overscroll-contain rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.4)] p-3 font-mono text-[11px] leading-relaxed space-y-1">
                        <div v-for="e in selectedLogDetail.entries" :key="e.id" class="break-all">
                          <span class="font-semibold" :class="logEntryLevelClass(e.level)">[{{ e.level.toUpperCase() }}]</span>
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
              </aside>
            </div>
          </Transition>
        </Teleport>
        </template>
      </div>

      <!-- ================= Tab 2: 调度管理（24h 日历 + 全局暂停与限流配额） ================= -->
      <div v-if="activeTab === 'scheduler'" class="space-y-5">
        <!-- 全局调度状态条（日历与配额共用，一眼掌握暂停/活跃槽位） -->
        <div
          v-if="quotaStatus"
          class="flex flex-wrap items-center justify-between gap-3 rounded-2xl border px-4 py-3"
          :class="
            quotaStatus.config.scheduler_paused
              ? 'border-amber-500/40 bg-amber-500/10 text-amber-600 dark:text-amber-300'
              : 'border-emerald-500/35 bg-emerald-500/10 text-emerald-600 dark:text-emerald-300'
          "
        >
          <div class="flex items-center gap-2.5 text-sm font-medium">
            <PauseCircle v-if="quotaStatus.config.scheduler_paused" class="h-5 w-5" />
            <PlayCircle v-else class="h-5 w-5" />
            <span>
              {{
                quotaStatus.config.scheduler_paused
                  ? `全局调度已暂停（${quotaStatus.config.pause_reason || '手动暂停'}）`
                  : `全局调度运行中 · 当前活跃槽位 ${quotaStatus.active_global} / ${quotaStatus.config.global_max_concurrency}`
              }}
            </span>
          </div>
          <Button v-if="canWriteTask" size="sm" :variant="quotaStatus.config.scheduler_paused ? 'default' : 'outline'" @click="handleTogglePause">
            {{ quotaStatus.config.scheduler_paused ? '恢复全局调度' : '一键暂停调度' }}
          </Button>
        </div>

        <div class="inline-flex items-center gap-1 rounded-full bg-[hsl(var(--muted)/0.75)] p-1 text-xs">
          <button
            type="button"
            class="inline-flex items-center gap-1.5 rounded-full px-3.5 py-1.5 font-medium transition cursor-pointer"
            :class="
              schedulerSubTab === 'calendar'
                ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs'
                : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
            "
            @click="selectSchedulerSubTab('calendar')"
          >
            <CalendarClock class="h-3.5 w-3.5" />
            24 小时调度日历
          </button>
          <button
            type="button"
            class="inline-flex items-center gap-1.5 rounded-full px-3.5 py-1.5 font-medium transition cursor-pointer"
            :class="
              schedulerSubTab === 'quota'
                ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs'
                : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
            "
            @click="selectSchedulerSubTab('quota')"
          >
            <Gauge class="h-3.5 w-3.5" />
            并发与限流配额
          </button>
        </div>

        <SchedulerCalendarSection v-if="schedulerSubTab === 'calendar'" />

        <div v-else class="max-w-3xl">
          <SettingCard title="全局并发与单账号限流配额" description="保护网盘账号免受多任务同时扫盘/转存触发风控限流" :icon="Gauge">
            <div class="grid grid-cols-1 gap-4 sm:grid-cols-3">
              <div>
                <label class="mb-1.5 block text-xs font-medium">全局最大并发任务数 (1-64)</label>
                <Input v-model.number="quotaForm.global_max_concurrency" type="number" min="1" max="64" :disabled="!canWriteTask" />
              </div>
              <div>
                <label class="mb-1.5 block text-xs font-medium">单账号并发上限 (1-16)</label>
                <Input v-model.number="quotaForm.per_account_max_concurrency" type="number" min="1" max="16" :disabled="!canWriteTask" />
              </div>
              <div>
                <label class="mb-1.5 block text-xs font-medium">单账号 API QPS 上限 (0.2-30)</label>
                <Input v-model.number="quotaForm.per_account_qps" type="number" step="0.2" min="0.2" max="30" :disabled="!canWriteTask" />
              </div>
            </div>
            <template #footer>
              <Button size="sm" :disabled="!canWriteTask || quotaSaving" @click="handleSaveQuota">
                {{ quotaSaving ? '保存中...' : '保存配额设置' }}
              </Button>
              <Button size="sm" variant="outline" :disabled="quotaLoading" @click="loadQuota">刷新实时状态</Button>
            </template>
          </SettingCard>
        </div>
      </div>

      <!-- ================= Tab 3: 探针与诊断（系统自检/探针 + 诊断模式与实时写锁） ================= -->
      <div v-if="activeTab === 'probes'" class="space-y-5">
        <div class="inline-flex items-center gap-1 rounded-full bg-[hsl(var(--muted)/0.75)] p-1 text-xs">
          <button
            type="button"
            class="inline-flex items-center gap-1.5 rounded-full px-3.5 py-1.5 font-medium transition cursor-pointer"
            :class="
              probesSubTab === 'health'
                ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs'
                : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
            "
            @click="selectProbesSubTab('health')"
          >
            <Activity class="h-3.5 w-3.5" />
            系统自检与探针
          </button>
          <button
            type="button"
            class="inline-flex items-center gap-1.5 rounded-full px-3.5 py-1.5 font-medium transition cursor-pointer"
            :class="
              probesSubTab === 'diagnostics'
                ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs'
                : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
            "
            @click="selectProbesSubTab('diagnostics')"
          >
            <Stethoscope class="h-3.5 w-3.5" />
            诊断模式与写锁
          </button>
        </div>

        <DiagnosticsSection v-if="probesSubTab === 'diagnostics'" />

        <template v-else>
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
              <div class="text-[11px] text-[hsl(var(--muted-foreground))]">延迟：{{ p.latency_ms }} ms</div>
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

        <SettingCard title="Prometheus 指标预览（/api/metrics/prometheus）" description="可直接对接 Prometheus / Grafana 抓取运行态指标" :icon="Activity">
          <pre class="max-h-72 overflow-auto rounded-xl bg-[hsl(var(--muted)/0.45)] p-3 font-mono text-[11px] leading-relaxed">{{
            prometheusText || '# 暂无指标输出'
          }}</pre>
        </SettingCard>
        </template>
      </div>

      <!-- ================= Tab 4: 维护与备份（备份/配置/安全 + 缓存与数据库维护） ================= -->
      <div v-if="activeTab === 'backup'" class="space-y-6">
        <div class="inline-flex items-center gap-1 rounded-full bg-[hsl(var(--muted)/0.75)] p-1 text-xs">
          <button
            type="button"
            class="inline-flex items-center gap-1.5 rounded-full px-3.5 py-1.5 font-medium transition cursor-pointer"
            :class="
              backupSubTab === 'snapshots'
                ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs'
                : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
            "
            @click="selectBackupSubTab('snapshots')"
          >
            <Archive class="h-3.5 w-3.5" />
            备份与安全
          </button>
          <button
            type="button"
            class="inline-flex items-center gap-1.5 rounded-full px-3.5 py-1.5 font-medium transition cursor-pointer"
            :class="
              backupSubTab === 'cache'
                ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs'
                : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
            "
            @click="selectBackupSubTab('cache')"
          >
            <Database class="h-3.5 w-3.5" />
            缓存与数据库维护
          </button>
        </div>

        <CacheSection v-if="backupSubTab === 'cache'" />

        <template v-else>
        <CredentialsHealthCard :can-write="canWriteUser" />
        <SettingCard title="一键备份与恢复（F-043）" description="打包 SQLite 在线快照、secrets.json 与声明式配置，并附带 SHA256 校验清单" :icon="Archive">
          <div class="flex flex-wrap items-center gap-2.5">
            <Input v-model="backupTag" placeholder="可选标签（如 before-upgrade）" class="h-9 w-56 text-xs" />
            <Button size="sm" :disabled="!canWriteUser || creatingBackup" @click="handleCreateBackup">
              <Archive class="mr-1 h-3.5 w-3.5" />
              {{ creatingBackup ? '打包中...' : '立即创建快照' }}
            </Button>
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
                  （{{ backupPreview.has_database_snapshot ? '支持：整库快照恢复 / 仅恢复配置' : '仅支持：仅恢复配置' }}）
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

        <SettingCard title="配置即代码（F-050）" description="脱敏导出或导入系统/302/配额配置，支持 dry-run 差异预检" :icon="FileCode2">
          <div class="flex flex-wrap gap-2">
            <Button size="sm" variant="outline" @click="handleExportConfig">
              <Download class="mr-1 h-3.5 w-3.5" /> 导出当前配置 JSON
            </Button>
            <Button v-if="canWriteUser" size="sm" variant="outline" @click="handleImportConfig(true)">
              <Upload class="mr-1 h-3.5 w-3.5" /> 预检差异（Dry Run）
            </Button>
            <Button v-if="canWriteUser" size="sm" @click="handleImportConfig(false)">应用导入配置</Button>
          </div>
          <textarea
            v-model="configJsonText"
            rows="7"
            placeholder="点击「导出当前配置 JSON」或粘贴声明式配置 JSON..."
            class="w-full rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] p-3 font-mono text-xs"
          />
          <pre v-if="configDiffPreview" class="max-h-48 overflow-auto rounded-xl bg-[hsl(var(--muted)/0.45)] p-3 font-mono text-[11px]">{{
            configDiffPreview
          }}</pre>
        </SettingCard>

        <SettingCard title="安全状态与活跃登录会话（F-048）" description="查看业务凭据静态加密状态，并可随时踢下线异常设备" :icon="ShieldCheck">
          <div v-if="securityStatus" class="grid grid-cols-2 gap-3 sm:grid-cols-4 text-xs">
            <div class="rounded-xl bg-[hsl(var(--muted)/0.4)] p-3">
              <div class="text-[hsl(var(--muted-foreground))]">凭据静态加密</div>
              <div class="mt-1 font-semibold" :class="securityStatus.fernet_enabled ? 'text-emerald-500' : 'text-amber-500'">
                {{ securityStatus.fernet_enabled ? 'Fernet 已启用' : '未启用' }}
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
                  {{ s.ip || '未知 IP' }}
                  <span v-if="s.is_current" class="ml-1.5 rounded-full bg-emerald-500/15 px-2 py-0.5 text-[10px] text-emerald-500">当前设备</span>
                </div>
                <div class="truncate text-[11px] text-[hsl(var(--muted-foreground))]">{{ s.user_agent || '-' }}</div>
              </div>
              <Button v-if="!s.is_current" size="sm" variant="ghost" @click="handleRevokeSession(s.id)">踢下线</Button>
            </div>
          </div>
        </SettingCard>
        </template>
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
