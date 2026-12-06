<script setup lang="ts">
import { ref, reactive, computed, watch, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { fetchDL302Config } from '@/api/dl302'
import { Button } from '@/components/ui/button'
import { parseServerDate } from '@/lib/datetime'
import { Badge } from '@/components/ui/badge'
import { Input } from '@/components/ui/input'
import { Card, CardContent } from '@/components/ui/card'
import { Skeleton } from '@/components/ui/skeleton'
import {
  AlertDialog,
  AlertDialogContent,
  AlertDialogHeader,
  AlertDialogFooter,
  AlertDialogTitle,
  AlertDialogDescription,
  AlertDialogCancel,
} from '@/components/ui/alert-dialog'
import {
  Plus,
  HardDrive,
  Pencil,
  Trash2,
  Radar,
  Power,
  Star,
  RotateCw,
  RefreshCw,
  CalendarCheck,
  QrCode,
  ShieldCheck,
  Smartphone,
  Database,
  FolderOpen,
  Save,
  AlertTriangle,
  HelpCircle,
  ScrollText,
  ExternalLink,
  X,
  ChevronDown,
  Zap,
  Activity,
} from 'lucide-vue-next'
import { useDriveAccountsQuery, useDriveTypesQuery, useDriveAccountProbeSchedulerQuery, useDriveAccountLsdirCacheStatusQuery } from '@/hooks/queries/extensions'
import {
  useCreateDriveAccountMutation,
  useUpdateDriveAccountMutation,
  useSetDriveAccountDefaultMutation,
  useRefreshDriveAccountProfilesMutation,
  useRefreshDriveAccountLsdirCacheMutation,
  usePatchDriveAccountProbeSchedulerMutation,
} from '@/hooks/mutations/extensions'
import {
  deleteDriveAccount,
  fetchDriveAccountReferences,
  getDriveAccountSignInJob,
  probeDriveAccount,
  setDriveAccountStatus,
  signInDriveAccount,
  startDriveAccountOpenToken,
  triggerDriveAccount115LifeDelta,
} from '@/api/extensions'
import { fetchOperationLogs, type OperationLogItem } from '@/api/opsCenter'
import { useQueryClient } from '@tanstack/vue-query'
import { useToast } from '@/composables/useToast'
import { useAuthStore } from '@/stores/auth'
import { DRIVE_ACCOUNT_WRITE } from '@/constants/permissions'
import { parseAuthChallenge, extractErrorMessage, supportsFullQrcodeAuth, supportsQrcodeAuth, supportsSmsLoginAuth, supportsTvQrcodeAuth } from '@/lib/driveAuth'
import { formatBytes, formatPercent, formatDateTime } from '@/lib/capacity'
import { isLsdirRefreshActive, lsdirRefreshBadge } from '@/lib/lsdirCache'
import { validateCrontab5, validateTimezone } from '@/lib/cron'
import DriveIcon from '@/components/business/drive/DriveIcon.vue'
import DriveAccountSheet from './DriveAccountSheet.vue'
import DriveAccountAuthDialog from './DriveAccountAuthDialog.vue'
import Cloud115LifeDialog from './Cloud115LifeDialog.vue'
import DriveFileTrashDialog from './DriveFileTrashDialog.vue'
import type { DriveAccountItem, DriveAccountAuthChallenge, DriveAccountLsdirCacheStatus } from '@/types/extensions'

const router = useRouter()
const { toast } = useToast()
const strmGlobalEnabled = ref<boolean | null>(null)
onMounted(() => {
  fetchDL302Config()
    .then((cfg) => {
      strmGlobalEnabled.value = Boolean(cfg?.strm_enabled)
    })
    .catch(() => {
      strmGlobalEnabled.value = null
    })
})
const fileTrashDialog = reactive<{ open: boolean; account: DriveAccountItem | null }>({
  open: false,
  account: null,
})
function openFileTrashDialog(account: DriveAccountItem) {
  fileTrashDialog.account = account
  fileTrashDialog.open = true
}
const queryClient = useQueryClient()
const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(DRIVE_ACCOUNT_WRITE))

const { data: accounts, isLoading, isFetching, refetch: refetchAccounts } = useDriveAccountsQuery()
const { data: driveTypes } = useDriveTypesQuery()
const { data: scheduler, isLoading: schedulerLoading } = useDriveAccountProbeSchedulerQuery()

const createMutation = useCreateDriveAccountMutation()
const updateMutation = useUpdateDriveAccountMutation()
const defaultMutation = useSetDriveAccountDefaultMutation()
const refreshProfilesMutation = useRefreshDriveAccountProfilesMutation()
const refreshCacheMutation = useRefreshDriveAccountLsdirCacheMutation()
const schedulerMutation = usePatchDriveAccountProbeSchedulerMutation()

// --- per-account loading sets ---
const probingIds = ref<Set<number>>(new Set())
const signingIds = ref<Set<number>>(new Set())
const cacheRefreshingIds = ref<Set<number>>(new Set())

// --- Sheet state ---
const sheetOpen = ref(false)
const editingAccount = ref<DriveAccountItem | null>(null)
const submitting = ref(false)

// --- Auth dialog state ---
const authDialog = reactive({
  open: false,
  accountId: 0,
  accountName: '',
  driveType: '',
  challenge: null as DriveAccountAuthChallenge | null,
  startQrcode: false,
  startSms: false,
})

// --- Delete dialog (R2-49 reference protection) ---
const deleteDialogOpen = ref(false)
const deletingAccount = ref<DriveAccountItem | null>(null)
const deleting = ref(false)
const deleteRefsLoading = ref(false)
const deleteRefs = ref<Record<string, number>>({})
const deleteRefsTotal = ref(0)
const deleteForceConfirm = ref(false)

// --- Cache refresh dialog ---
const cacheDialogOpen = ref(false)
const cacheDialogAccount = ref<DriveAccountItem | null>(null)

// --- F-063: 网盘账号日志侧边抽屉（支持动作筛选 + 脱敏详情展开 + 底部跳转运行日志中心） ---
const DRIVE_LOG_ACTION_LABELS: Record<string, string> = {
  sign_in: '账号签到',
  probe: '连通探测',
  refresh_cache: '目录缓存',
  create: '新增账号',
  update: '更新配置',
  rename: '重命名',
  set_status: '启停切换',
  set_default: '设为默认',
  delete: '删除账号',
  auto_disable: '自动禁用',
  dl2_cooldown: '302 冷却',
}

function driveLogActionLabel(action?: string) {
  return DRIVE_LOG_ACTION_LABELS[String(action || '')] || action || '操作'
}

type AccountLogFilter = 'all' | 'sign_in' | 'probe' | 'refresh_cache' | 'config' | 'failed'
const diagDialog = reactive({
  open: false,
  account: null as DriveAccountItem | null,
  loading: false,
  filter: 'all' as AccountLogFilter,
  expandedId: null as number | null,
  logs: [] as OperationLogItem[],
  total: 0,
})

async function loadDiagLogs() {
  const account = diagDialog.account
  if (!account) return
  diagDialog.loading = true
  try {
    const params: Parameters<typeof fetchOperationLogs>[0] = {
      module: 'drive_account',
      target_id: String(account.id),
      page: 1,
      page_size: 30,
    }
    if (diagDialog.filter === 'failed') {
      params.status = 'failed'
    } else if (diagDialog.filter === 'sign_in' || diagDialog.filter === 'probe' || diagDialog.filter === 'refresh_cache') {
      params.action = diagDialog.filter
    }
    const res = await fetchOperationLogs(params)
    let items = res.items || []
    if (diagDialog.filter === 'config') {
      items = items.filter((it) => ['create', 'update', 'rename', 'set_status', 'set_default', 'delete'].includes(it.action))
    }
    diagDialog.logs = items
    diagDialog.total = diagDialog.filter === 'config' ? items.length : Number(res.total || items.length)
  } catch {
    diagDialog.logs = []
    diagDialog.total = 0
  } finally {
    diagDialog.loading = false
  }
}

async function openDiagLogs(account: DriveAccountItem, initialFilter: AccountLogFilter = 'all') {
  diagDialog.account = account
  diagDialog.filter = initialFilter
  diagDialog.expandedId = null
  diagDialog.open = true
  diagDialog.logs = []
  await loadDiagLogs()
}

function changeDiagFilter(next: AccountLogFilter) {
  if (diagDialog.filter === next) return
  diagDialog.filter = next
  diagDialog.expandedId = null
  void loadDiagLogs()
}

function jumpToAllDriveLogs(account?: DriveAccountItem | null) {
  diagDialog.open = false
  const query: Record<string, string> = { tab: 'logs', module: 'drive_account' }
  if (account) {
    query.target_id = String(account.id)
    query.q = account.name
  }
  void router.push({ path: '/logs', query })
}

// --- Probe scheduler form ---
const schedulerForm = reactive({
  enabled: true,
  crontab: '0 4 * * *',
  timezone: 'Asia/Shanghai',
  enabled_only: true,
})
const schedulerSaving = ref(false)

// keep form in sync with server data
watch(
  scheduler,
  (val) => {
    if (!val) return
    schedulerForm.enabled = Boolean(val.enabled)
    schedulerForm.crontab = String(val.crontab || '0 4 * * *')
    schedulerForm.timezone = String(val.timezone || 'Asia/Shanghai')
    schedulerForm.enabled_only = Boolean(val.enabled_only)
  },
  { immediate: true },
)

// --- Filters ---
const filters = reactive({
  keyword: '',
  drive_type: '',
  status: 'all' as 'all' | 'enabled' | 'disabled',
  warnings_only: false,
})

const driveTypesList = computed(() => driveTypes.value || [])
const accountList = computed(() => accounts.value || [])

function getDriveTypeName(code: string) {
  return driveTypesList.value.find((item) => item.code === code)?.drive_name || code
}

function isWarning(account: DriveAccountItem) {
  return (account.usage_ratio || 0) >= (account.capacity_warning_threshold || 100) / 100
}

const filteredAccounts = computed(() =>
  accountList.value.filter((item) => {
    const kw = filters.keyword.trim().toLowerCase()
    const matchesKeyword =
      !kw ||
      [item.name, item.profile?.nickname, item.profile?.username].some((v) =>
        String(v || '').toLowerCase().includes(kw),
      )
    const matchesDrive = !filters.drive_type || item.drive_type === filters.drive_type
    const matchesStatus =
      filters.status === 'all' ||
      (filters.status === 'enabled' && item.enabled) ||
      (filters.status === 'disabled' && !item.enabled)
    const matchesWarning = !filters.warnings_only || isWarning(item)
    return matchesKeyword && matchesDrive && matchesStatus && matchesWarning
  }),
)

const summary = computed(() => ({
  account_count: accountList.value.length,
  enabled_count: accountList.value.filter((i) => i.enabled).length,
  default_count: accountList.value.filter((i) => i.is_default).length,
  warning_count: accountList.value.filter((i) => isWarning(i)).length,
}))

// --- status display (FIX: backend uses 'active', not 'ok') ---
function getStatusMeta(account: DriveAccountItem): { dot: string; label: string; text: string } {
  if (!account.enabled) return { dot: 'bg-gray-400', label: '已禁用', text: 'text-[hsl(var(--muted-foreground))]' }
  const st = String(account.runtime_status || '').trim().toLowerCase()
  if (st === 'active') return { dot: 'bg-green-500', label: '在线', text: 'text-green-600 dark:text-green-400' }
  if (st === 'error') return { dot: 'bg-red-500', label: '异常', text: 'text-red-500' }
  if (st === 'inactive') return { dot: 'bg-amber-500', label: '离线', text: 'text-amber-600 dark:text-amber-400' }
  return { dot: 'bg-gray-400', label: '未探测', text: 'text-[hsl(var(--muted-foreground))]' }
}

function formatCooldownLabel(iso?: string | null): string {
  if (!iso) return ''
  const dt = parseServerDate(iso)
  if (!dt || dt.getTime() <= Date.now()) return ''
  const hh = String(dt.getHours()).padStart(2, '0')
  const mm = String(dt.getMinutes()).padStart(2, '0')
  return `冷却中（至 ${hh}:${mm}）`
}

function hasAnyConfigValue(config: Record<string, any>) {
  return Object.values(config || {}).some((value) => {
    if (typeof value === 'boolean') return value
    if (typeof value === 'number') return !Number.isNaN(value)
    return String(value ?? '').trim() !== ''
  })
}

function invalidateAccounts() {
  queryClient.invalidateQueries({ queryKey: ['drive-accounts'] })
}

// --- lsdir cache refresh status ---
// 账号列表自带一份刷新状态（首屏可直接渲染），轻量级状态接口在有刷新进行时接管轮询。
const { data: cacheStatusList } = useDriveAccountLsdirCacheStatusQuery(() => accountList.value.some((item) => item.has_302_path))

const cacheStatusMap = computed(() => {
  const map = new Map<number, DriveAccountLsdirCacheStatus>()
  for (const account of accountList.value) {
    if (account.lsdir_cache_refresh) map.set(account.id, account.lsdir_cache_refresh)
  }
  for (const status of cacheStatusList.value || []) {
    map.set(status.account_id, status)
  }
  return map
})

function getCacheStatus(account: DriveAccountItem): DriveAccountLsdirCacheStatus | null {
  return cacheStatusMap.value.get(account.id) || null
}

function isCacheRefreshing(account: DriveAccountItem): boolean {
  return cacheRefreshingIds.value.has(account.id) || isLsdirRefreshActive(getCacheStatus(account))
}

function getCacheStatusMeta(account: DriveAccountItem) {
  return lsdirRefreshBadge(getCacheStatus(account))
}

function getCardPathMeta(account: DriveAccountItem): {
  dynamicPath: string
  staticPath: string
  strmPath: string
  showSplit: boolean
  showExtraStrm: boolean
  fullTitle: string
} {
  const dynamicPath = String(account.lsdir_cache_base_path || account.config?.['302_path'] || '').trim()
  const staticPath = String(account.lsdir_cache_static_base_path || '').trim()
  const strmPath = String(account.strm_scan_base_path || '').trim()
  const showSplit = Boolean(staticPath && staticPath !== dynamicPath)
  const showExtraStrm = Boolean(strmPath && strmPath !== staticPath && strmPath !== dynamicPath)
  const parts: string[] = []
  if (dynamicPath) parts.push(`${showSplit ? '动态缓存' : '缓存路径'}：${dynamicPath}`)
  if (showSplit) parts.push(`静态媒体库：${staticPath}`)
  if (showExtraStrm) parts.push(`STRM 扫描：${strmPath}`)
  return {
    dynamicPath,
    staticPath,
    strmPath,
    showSplit,
    showExtraStrm,
    fullTitle: parts.join(' ｜ ') || '-',
  }
}

function invalidateCacheStatus() {
  queryClient.invalidateQueries({ queryKey: ['drive-account-lsdir-cache-status'] })
}

// 只对本页手动发起的刷新做结果提示，避免 CAS/同步任务的后台刷新刷屏
const manualRefreshAccountIds = ref<Set<number>>(new Set())
const lastSeenCacheStatus = new Map<number, string>()

watch(
  cacheStatusMap,
  (map) => {
    for (const [accountId, status] of map) {
      const previous = lastSeenCacheStatus.get(accountId)
      lastSeenCacheStatus.set(accountId, status.status)
      if (!previous || previous === status.status) continue
      if (!manualRefreshAccountIds.value.has(accountId)) continue
      const accountName = accountList.value.find((item) => item.id === accountId)?.name || `#${accountId}`
      if (status.status === 'completed') {
        toast.success(`${accountName} 缓存刷新完成：${status.scanned_dirs ?? 0} 目录/${status.cached_items ?? 0} 项`)
      } else if (status.status === 'failed' || status.status === 'interrupted') {
        toast.error(`${accountName} 缓存刷新失败：${status.last_error || '未知错误'}`)
      } else {
        continue
      }
      const next = new Set(manualRefreshAccountIds.value)
      next.delete(accountId)
      manualRefreshAccountIds.value = next
      invalidateAccounts()
    }
  },
  { deep: true },
)

const expandedMoreCardIds = ref<Set<number>>(new Set())
function toggleCardMoreActions(accountId: number) {
  const next = new Set(expandedMoreCardIds.value)
  if (next.has(accountId)) next.delete(accountId)
  else next.add(accountId)
  expandedMoreCardIds.value = next
}

function getAccountCapabilityPills(account: DriveAccountItem): Array<{ label: string; cls: string; title: string }> {
  const pills: Array<{ label: string; cls: string; title: string }> = []
  const cfg = (account.config || {}) as Record<string, any>
  const dt = String(account.drive_type || '').trim().toLowerCase()
  const hasOpenApi = Boolean(
    String(cfg.open_access_token || '').trim() ||
      String(cfg.open_client_id || '').trim() ||
      String(cfg.open_client_secret || '').trim(),
  )
  if (hasOpenApi && (dt === '115' || dt === '123pan' || dt === 'aliyun')) {
    pills.push({
      label: 'OpenAPI',
      cls: 'border-sky-500/35 bg-sky-500/10 text-sky-700 dark:text-sky-300',
      title: '已配置开放平台凭据，列目录与取链优先走官方 OpenAPI 通道',
    })
  }
  if (dt === '115') {
    if (cfg.life_realtime_enabled) {
      const sec = Number(cfg.life_realtime_interval_seconds) || 20
      pills.push({
        label: `实时 ${sec}s`,
        cls: 'border-emerald-500/35 bg-emerald-500/12 text-emerald-700 dark:text-emerald-300',
        title: `115 生活事件高频实时守护已启用（每 ${sec} 秒）`,
      })
    } else if (cfg.life_delta_enabled) {
      const min = Number(cfg.life_delta_interval_minutes) || 5
      pills.push({
        label: `定时增量 ${min}m`,
        cls: 'border-teal-500/35 bg-teal-500/10 text-teal-700 dark:text-teal-300',
        title: `115 生活事件定时增量已启用（每 ${min} 分钟）`,
      })
    }
    if (cfg.fast_flat_scan_enabled) {
      pills.push({
        label: '扁平快扫',
        cls: 'border-indigo-500/35 bg-indigo-500/10 text-indigo-700 dark:text-indigo-300',
        title: '已启用 115 show_dir=0 扁平全量极速建库',
      })
    }
  }
  if (dt === 'baidu' && cfg.fast_listall_enabled) {
    pills.push({
      label: 'listall 极速',
      cls: 'border-indigo-500/35 bg-indigo-500/10 text-indigo-700 dark:text-indigo-300',
      title: '已启用百度网盘二级分治 listall 极速扫盘',
    })
  }
  return pills
}

// --- Sheet ---
function openCreateSheet() {
  editingAccount.value = null
  sheetOpen.value = true
}
function openEditSheet(account: DriveAccountItem) {
  editingAccount.value = account
  sheetOpen.value = true
}
function closeSheet() {
  sheetOpen.value = false
  editingAccount.value = null
}

async function handleSave(payload: {
  name: string
  drive_type: string
  config: Record<string, any>
  enabled: boolean
  is_default: boolean
  priority: number
  capacity_warning_threshold: number
}) {
  if (!editingAccount.value && !hasAnyConfigValue(payload.config)) {
    toast.error('请填写当前网盘所需的登录参数')
    return
  }
  submitting.value = true
  try {
    if (editingAccount.value) {
      const updated = await updateMutation.mutateAsync({
        accountId: editingAccount.value.id,
        payload: {
          name: payload.name,
          config: payload.config,
          enabled: payload.enabled,
          is_default: payload.is_default,
          priority: payload.priority,
          capacity_warning_threshold: payload.capacity_warning_threshold,
        },
      })
      const refsMoved = updated?.refs_updated
      if (refsMoved && Object.keys(refsMoved).length > 0) {
        const summary = Object.entries(refsMoved)
          .filter(([, n]) => n > 0)
          .map(([k, n]) => `${n} 个${k}`)
          .join('、')
        toast.success(summary ? `账号已改名，已同步更新 ${summary}` : '账号已更新')
      } else {
        toast.success('账号已更新')
      }
      const editingId = editingAccount.value.id
      const editingDriveType = editingAccount.value.drive_type
      const hasCredentialChange = [
        'username',
        'password',
        'cookie',
        'authorization',
        'ssoncookie',
        'refresh_token',
        'phone_number',
        'open_access_token',
        'open_refresh_token',
        'open_client_id',
        'open_client_secret',
      ].some(
        (k) => {
          const val = String(payload.config?.[k] ?? '').trim()
          return val !== '' && !val.startsWith('***')
        },
      )
      closeSheet()
      if (hasCredentialChange && payload.enabled) {
        try {
          await probeDriveAccount(editingId, { silentToast: true })
          invalidateAccounts()
        } catch (e) {
          const challenge = parseAuthChallenge(e)
          if (challenge) {
            invalidateAccounts()
            toast.info('账号凭据登录需要二次验证（短信/图形码），请继续完成验证')
            openAuthByChallenge(editingId, payload.name, editingDriveType, challenge)
            return
          }
          invalidateAccounts()
        }
      }
    } else {
      const created = await createMutation.mutateAsync(payload)
      closeSheet()
      toast.success('账号已创建，正在探测...')
      try {
        const probed = await probeDriveAccount(created.id, { silentToast: true })
        if (probed?.profile?.capacity_supported === false) {
          toast.info('TV 扫码凭据有效（暂不支持容量查询）', {
            description: probed.profile.capacity_reason || '如需查询容量与 302 直链，请点击编辑补充浏览器 Cookie。',
          })
        } else {
          toast.success('探测完成')
        }
        invalidateAccounts()
      } catch (e) {
        const challenge = parseAuthChallenge(e)
        if (challenge) {
          invalidateAccounts()
          toast.info('该账号需要二次认证，请继续完成验证')
          openAuthByChallenge(created.id, payload.name, payload.drive_type, challenge)
          return
        }
        toast.info('账号已创建，但探测失败，请稍后重试')
        invalidateAccounts()
      }
    }
  } catch (e) {
    toast.error(extractErrorMessage(e))
  } finally {
    submitting.value = false
  }
}

// --- Delete (R2-49 reference check + force confirm) ---
async function openDeleteDialog(account: DriveAccountItem) {
  deletingAccount.value = account
  deleteDialogOpen.value = true
  deleteRefs.value = {}
  deleteRefsTotal.value = 0
  deleteForceConfirm.value = false
  deleteRefsLoading.value = true
  try {
    const res = await fetchDriveAccountReferences(account.id)
    deleteRefs.value = res.references || {}
    deleteRefsTotal.value = Number(res.total || 0)
  } catch {
    deleteRefs.value = {}
    deleteRefsTotal.value = 0
  } finally {
    deleteRefsLoading.value = false
  }
}
async function confirmDelete() {
  if (!deletingAccount.value) return
  if (deleteRefsTotal.value > 0 && !deleteForceConfirm.value) {
    toast.error('请先勾选确认停用关联配置')
    return
  }
  deleting.value = true
  try {
    const res = await deleteDriveAccount(deletingAccount.value.id, deleteRefsTotal.value > 0 && deleteForceConfirm.value)
    const disabledMap = res?.disabled || {}
    const disabledText = Object.entries(disabledMap)
      .filter(([, n]) => n > 0)
      .map(([k, n]) => `${n} 个${k}`)
      .join('、')
    toast.success(disabledText ? `账号已删除，并已自动停用 ${disabledText}` : '账号已删除')
    deleteDialogOpen.value = false
    deletingAccount.value = null
    invalidateAccounts()
  } catch (e) {
    toast.error(extractErrorMessage(e, '删除失败'))
  } finally {
    deleting.value = false
  }
}

// --- R2-58: 天翼 302 令牌独立获取（触发短信二次校验闭环） ---
const openTokenIds = ref<Set<number>>(new Set())
const lifeDeltaIds = ref<Set<number>>(new Set())
const lifeDialog = reactive<{ open: boolean; account: DriveAccountItem | null }>({
  open: false,
  account: null,
})

function open115LifeDialog(account: DriveAccountItem) {
  lifeDialog.account = account
  lifeDialog.open = true
}

function formatLifeCursorTs(ts?: number | null): string {
  if (!ts || ts <= 0) return ''
  const d = new Date(ts * 1000)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

async function handle115LifeDelta(account: DriveAccountItem) {
  if (lifeDeltaIds.value.has(account.id)) return
  lifeDeltaIds.value = new Set(lifeDeltaIds.value).add(account.id)
  try {
    const res = await triggerDriveAccount115LifeDelta(account.id, { trigger_strm: true })
    if (res.ok) {
      toast.success(`账号「${account.name}」115 秒级增量同步完成`, {
        description: res.message,
      })
      invalidateAccounts()
    } else {
      toast.error(`账号「${account.name}」115 秒级增量同步失败`, {
        description: res.message,
      })
    }
  } catch (e) {
    toast.error(extractErrorMessage(e, '触发 115 生活事件增量同步失败'))
  } finally {
    const next = new Set(lifeDeltaIds.value)
    next.delete(account.id)
    lifeDeltaIds.value = next
  }
}

function needsCloud189OpenToken(account: DriveAccountItem): boolean {
  if (String(account.drive_type || '').toLowerCase() !== 'cloud189') return false
  if (account.token_pending) return true
  const cfg = (account.config || {}) as Record<string, any>
  return !String(cfg.refresh_token || cfg.refreshToken || '').trim()
}

async function handleStartOpenToken(account: DriveAccountItem) {
  openTokenIds.value = new Set(openTokenIds.value).add(account.id)
  try {
    await startDriveAccountOpenToken(account.id)
    toast.success(`账号「${account.name}」已获取 302 令牌并同步 dl302`)
    invalidateAccounts()
  } catch (e) {
    const challenge = parseAuthChallenge(e)
    if (challenge) {
      toast.info('获取天翼 302 令牌需要短信二次校验，请查收验证码')
      openAuthByChallenge(account.id, account.name, account.drive_type, challenge)
      return
    }
    toast.error(extractErrorMessage(e, '获取天翼 302 令牌失败'))
  } finally {
    const next = new Set(openTokenIds.value)
    next.delete(account.id)
    openTokenIds.value = next
  }
}

// --- Probe (with auth challenge handling) ---
async function handleProbe(account: DriveAccountItem) {
  probingIds.value = new Set(probingIds.value).add(account.id)
  try {
    const probed = await probeDriveAccount(account.id, { silentToast: true })
    if (probed?.profile?.capacity_supported === false) {
      toast.info('TV 扫码凭据有效，但无法查询容量', {
        description:
          probed.profile.capacity_reason ||
          'TV 扫码模式不含网页 Cookie，请点「编辑」粘贴浏览器 Cookie 后再探测容量。',
      })
    } else if (probed?.total_space && probed.total_space > 0) {
      toast.success('账号已探测并刷新容量快照')
    } else {
      toast.info('账号连通正常，但未获取到容量数据', {
        description: '该网盘接口未返回空间信息，或需补充完整网页 Cookie。',
      })
    }
    invalidateAccounts()
  } catch (e) {
    const challenge = parseAuthChallenge(e)
    if (challenge) {
      invalidateAccounts()
      toast.info('该账号需要二次认证，请继续完成验证')
      openAuthByChallenge(account.id, account.name, account.drive_type, challenge)
      return
    }
    toast.error(extractErrorMessage(e, '探测失败'))
  } finally {
    const next = new Set(probingIds.value)
    next.delete(account.id)
    probingIds.value = next
  }
}

// --- Toggle status (with auth challenge handling) ---
async function handleToggleStatus(account: DriveAccountItem) {
  const newEnabled = !account.enabled
  try {
    await setDriveAccountStatus(account.id, newEnabled, { silentToast: true })
    toast.success(newEnabled ? '已启用' : '已禁用')
    invalidateAccounts()
  } catch (e) {
    const challenge = parseAuthChallenge(e)
    if (challenge) {
      invalidateAccounts()
      toast.info('该账号需要二次认证，请继续完成验证')
      openAuthByChallenge(account.id, account.name, account.drive_type, challenge)
      return
    }
    toast.error(extractErrorMessage(e))
  }
}

// --- Set default ---
async function handleSetDefault(account: DriveAccountItem) {
  try {
    await defaultMutation.mutateAsync(account.id)
    toast.success('该驱动默认账号已更新')
  } catch (e) {
    toast.error(extractErrorMessage(e))
  }
}

// --- Sign in (async job polling) ---
async function handleSignIn(account: DriveAccountItem) {
  signingIds.value = new Set(signingIds.value).add(account.id)
  try {
    const result = await signInDriveAccount(account.id, { silentToast: true })
    if (result?.async && result?.job_id) {
      toast.info('签到任务已提交，后台执行中')
      for (;;) {
        await new Promise((resolve) => window.setTimeout(resolve, 1500))
        const job = await getDriveAccountSignInJob(String(result.job_id))
        const status = String(job?.status ?? '')
        if (status === 'pending' || status === 'running') continue
        if (status === 'succeeded') {
          const message = job?.result?.raw?.summary_message ?? job?.message ?? job?.result?.message ?? '签到成功'
          toast.success(String(message))
          invalidateAccounts()
          return
        }
        throw new Error(String(job?.message ?? job?.error?.message ?? '签到失败'))
      }
    }
    toast.success(result?.message ? String(result.message) : '签到成功')
    invalidateAccounts()
  } catch (e) {
    toast.error(extractErrorMessage(e, '签到失败'))
  } finally {
    const next = new Set(signingIds.value)
    next.delete(account.id)
    signingIds.value = next
  }
}

// --- Refresh all profiles ---
async function handleRefreshProfiles() {
  try {
    await refreshProfilesMutation.mutateAsync()
    toast.success('全部账号容量快照已刷新')
  } catch (e) {
    toast.error(extractErrorMessage(e, '刷新失败'))
  }
}

// --- lsdir cache refresh ---
function openCacheDialog(account: DriveAccountItem) {
  if (!account.has_302_path) return
  cacheDialogAccount.value = account
  cacheDialogOpen.value = true
}
async function confirmCacheRefresh(rescanStatic: boolean) {
  const account = cacheDialogAccount.value
  if (!account) return
  cacheDialogOpen.value = false
  cacheRefreshingIds.value = new Set(cacheRefreshingIds.value).add(account.id)
  manualRefreshAccountIds.value = new Set(manualRefreshAccountIds.value).add(account.id)
  try {
    const result = await refreshCacheMutation.mutateAsync({ accountId: account.id, rescanStatic })
    if (result.reason === 'running') {
      toast.info('缓存刷新任务已在后台执行中，完成后会自动触发 STRM 对账')
    } else if (result.static_requested && result.static_queued) {
      toast.success('普通缓存与静态目录重扫任务已提交，完成后会自动触发 STRM 对账')
    } else if (result.static_requested && !result.static_queued) {
      toast.info(`普通缓存刷新已提交，完成后会自动触发 STRM 对账；静态目录未重扫：${result.static_skipped_reason || '未配置静态目录'}`)
    } else {
      toast.success('缓存刷新任务已提交，完成后会自动触发 STRM 对账')
    }
    invalidateCacheStatus()
  } catch (e) {
    toast.error(extractErrorMessage(e, '刷新缓存失败'))
    const next = new Set(manualRefreshAccountIds.value)
    next.delete(account.id)
    manualRefreshAccountIds.value = next
  } finally {
    const next = new Set(cacheRefreshingIds.value)
    next.delete(account.id)
    cacheRefreshingIds.value = next
    cacheDialogAccount.value = null
  }
}

// --- Auth dialog helpers ---
function openAuthByChallenge(
  accountId: number,
  accountName: string,
  driveType: string,
  challenge: DriveAccountAuthChallenge,
) {
  authDialog.accountId = accountId
  authDialog.accountName = accountName
  authDialog.driveType = driveType
  authDialog.challenge = challenge
  authDialog.startQrcode = false
  authDialog.startSms = false
  authDialog.open = true
}
function openAuth(account: DriveAccountItem, startQrcode = false, startSms = false) {
  authDialog.accountId = account.id
  authDialog.accountName = account.name
  authDialog.driveType = account.drive_type
  authDialog.challenge = null
  authDialog.startQrcode = startQrcode
  authDialog.startSms = startSms
  authDialog.open = true
}
function closeAuthDialog() {
  authDialog.open = false
  authDialog.challenge = null
  authDialog.startQrcode = false
  authDialog.startSms = false
}
function handleAuthSuccess() {
  closeAuthDialog()
  invalidateAccounts()
}

// --- Probe scheduler save ---
async function saveScheduler() {
  if (!canWrite.value) return
  const cronCheck = validateCrontab5(schedulerForm.crontab)
  if (!cronCheck.ok) {
    toast.error(cronCheck.message)
    return
  }
  const tzCheck = validateTimezone(schedulerForm.timezone)
  if (!tzCheck.ok) {
    toast.error(tzCheck.message)
    return
  }
  schedulerSaving.value = true
  try {
    await schedulerMutation.mutateAsync({
      enabled: schedulerForm.enabled,
      crontab: cronCheck.normalized || schedulerForm.crontab,
      timezone: tzCheck.normalized || schedulerForm.timezone,
      enabled_only: schedulerForm.enabled_only,
    })
    toast.success('调度配置已保存')
  } catch (e) {
    toast.error(extractErrorMessage(e, '保存失败'))
  } finally {
    schedulerSaving.value = false
  }
}
</script>

<template>
  <div>
    <!-- Header -->
    <div class="mb-5 flex flex-wrap items-center justify-between gap-3">
      <div>
        <h2 class="text-lg font-semibold text-[hsl(var(--foreground))]">💽 网盘账号</h2>
        <p class="mt-0.5 text-sm text-[hsl(var(--muted-foreground))]">管理已绑定的网盘账号、探测状态与自动调度</p>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <Button variant="outline" size="sm" @click="jumpToAllDriveLogs(null)">
          <ScrollText class="mr-1 h-4 w-4" />
          账号日志
        </Button>
        <Button variant="outline" size="sm" :disabled="isFetching" @click="refetchAccounts()">
          <RefreshCw class="mr-1 h-4 w-4" :class="{ 'animate-spin': isFetching }" />
          刷新列表
        </Button>
        <Button variant="outline" size="sm" :disabled="refreshProfilesMutation.isPending.value" @click="handleRefreshProfiles">
          <RotateCw class="mr-1 h-4 w-4" :class="{ 'animate-spin': refreshProfilesMutation.isPending.value }" />
          刷新全部容量
        </Button>
        <Button v-if="canWrite" size="sm" @click="openCreateSheet">
          <Plus class="mr-1 h-4 w-4" />
          添加账号
        </Button>
      </div>
    </div>

    <!-- v2.41.5: 跨页联动提醒（配好网盘目录但全局 STRM 必选总开关尚未开启） -->
    <div
      v-if="strmGlobalEnabled === false && (accounts?.length || 0) > 0"
      class="mb-4 flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-amber-500/40 bg-amber-500/10 px-4 py-3 text-xs text-amber-800 dark:text-amber-200"
    >
      <div class="flex items-start gap-2 min-w-0">
        <AlertTriangle class="mt-0.5 h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
        <div class="space-y-0.5">
          <div class="font-semibold">全局「STRM 生成总开关」尚未开启（必选项）</div>
          <p class="opacity-90">仅配置网盘账号与媒体目录不会自动输出 .strm 文件，请前往开启 STRM 总开关。</p>
        </div>
      </div>
      <Button size="sm" variant="outline" class="shrink-0" @click="router.push('/drives/strm?sub=config')">
        前往开启 STRM
      </Button>
    </div>

    <!-- Summary metrics -->
    <div class="mb-5 grid grid-cols-2 gap-3 lg:grid-cols-4">
      <div class="glass-tile">
        <div class="glass-tile__top">
          <span class="glass-tile__emoji">👤</span>
          <span class="glass-tile__label">账号总数</span>
        </div>
        <div class="glass-tile__value">{{ summary.account_count }}</div>
      </div>
      <div class="glass-tile">
        <div class="glass-tile__top">
          <span class="glass-tile__emoji">✅</span>
          <span class="glass-tile__label">启用账号</span>
        </div>
        <div class="glass-tile__value text-green-600 dark:text-green-400">{{ summary.enabled_count }}</div>
      </div>
      <div class="glass-tile">
        <div class="glass-tile__top">
          <span class="glass-tile__emoji">⭐</span>
          <span class="glass-tile__label">默认账号（按驱动）</span>
        </div>
        <div class="glass-tile__value">{{ summary.default_count }}</div>
      </div>
      <div class="glass-tile">
        <div class="glass-tile__top">
          <span class="glass-tile__emoji">⚠️</span>
          <span class="glass-tile__label">预警账号</span>
        </div>
        <div class="glass-tile__value" :class="summary.warning_count ? 'text-red-500' : ''">
          {{ summary.warning_count }}
        </div>
      </div>
    </div>

    <!-- Filters -->
    <div class="mb-4 flex flex-wrap items-center gap-3">
      <Input v-model="filters.keyword" placeholder="搜索账号名 / 昵称" class="w-full sm:w-56" />
      <select
        v-model="filters.drive_type"
        class="h-9 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 text-sm text-[hsl(var(--foreground))] focus:outline-none focus:ring-1 focus:ring-[hsl(var(--ring))]"
      >
        <option value="">全部类型</option>
        <option v-for="item in driveTypesList" :key="item.code" :value="item.code">{{ item.drive_name }}</option>
      </select>
      <div class="flex gap-1 rounded-md border border-[hsl(var(--border))] p-0.5">
        <button
          v-for="opt in [
            { label: '全部', value: 'all' },
            { label: '启用', value: 'enabled' },
            { label: '禁用', value: 'disabled' },
          ]"
          :key="opt.value"
          class="rounded px-3 py-1 text-sm transition-colors"
          :class="filters.status === opt.value
            ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]'
            : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
          @click="filters.status = opt.value as any"
        >
          {{ opt.label }}
        </button>
      </div>
      <label class="flex cursor-pointer items-center gap-2 text-sm text-[hsl(var(--foreground))]">
        <button
          class="relative h-5 w-9 rounded-full transition-colors"
          :class="filters.warnings_only ? 'bg-[hsl(var(--primary))]' : 'bg-[hsl(var(--muted))]'"
          @click="filters.warnings_only = !filters.warnings_only"
        >
          <span class="absolute top-0.5 h-4 w-4 rounded-full bg-white transition-transform" :class="filters.warnings_only ? 'left-[18px]' : 'left-0.5'" />
        </button>
        仅看预警
      </label>
    </div>

    <!-- Probe scheduler -->
    <div class="mb-6 rounded-lg border border-[hsl(var(--border))] p-4">
      <div class="mb-3">
        <div class="flex items-center gap-2">
          <CalendarCheck class="h-4 w-4 text-[hsl(var(--muted-foreground))]" />
          <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">自动探测 / 签到调度</h3>
        </div>
        <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
          按 Crontab 定时校验网盘 Cookie/令牌有效性、刷新可用容量快照，并对支持每日签到的网盘自动执行签到；勾选「仅启用账号」可跳过已停用账号。
        </p>
      </div>
      <div v-if="schedulerLoading" class="flex flex-wrap gap-3">
        <Skeleton class="h-9 w-40 rounded-md" />
        <Skeleton class="h-9 w-40 rounded-md" />
      </div>
      <div v-else class="flex flex-wrap items-center gap-4">
        <label class="flex cursor-pointer items-center gap-2 text-sm text-[hsl(var(--foreground))]">
          <button
            class="relative h-5 w-9 rounded-full transition-colors"
            :class="schedulerForm.enabled ? 'bg-[hsl(var(--primary))]' : 'bg-[hsl(var(--muted))]'"
            @click="schedulerForm.enabled = !schedulerForm.enabled"
          >
            <span class="absolute top-0.5 h-4 w-4 rounded-full bg-white transition-transform" :class="schedulerForm.enabled ? 'left-[18px]' : 'left-0.5'" />
          </button>
          启用调度
        </label>
        <div class="flex items-center gap-2">
          <span class="flex items-center gap-1 text-sm text-[hsl(var(--muted-foreground))]">
            Crontab
            <a
              href="http://tool.lu/crontab"
              target="_blank"
              rel="noopener noreferrer"
              title="crontab 表达式在线工具（新页面打开）"
              class="transition-colors hover:text-[hsl(var(--primary))]"
            >
              <HelpCircle class="h-3.5 w-3.5" />
            </a>
          </span>
          <Input v-model="schedulerForm.crontab" placeholder="0 4 * * *" class="w-40" />
        </div>
        <div class="flex items-center gap-2">
          <span class="text-sm text-[hsl(var(--muted-foreground))]">时区</span>
          <Input v-model="schedulerForm.timezone" placeholder="Asia/Shanghai" class="w-40" />
        </div>
        <label class="flex cursor-pointer items-center gap-2 text-sm text-[hsl(var(--foreground))]">
          <button
            class="relative h-5 w-9 rounded-full transition-colors"
            :class="schedulerForm.enabled_only ? 'bg-[hsl(var(--primary))]' : 'bg-[hsl(var(--muted))]'"
            @click="schedulerForm.enabled_only = !schedulerForm.enabled_only"
          >
            <span class="absolute top-0.5 h-4 w-4 rounded-full bg-white transition-transform" :class="schedulerForm.enabled_only ? 'left-[18px]' : 'left-0.5'" />
          </button>
          仅启用账号
        </label>
        <Button size="sm" :disabled="!canWrite || schedulerSaving" @click="saveScheduler">
          <Save class="mr-1 h-4 w-4" />
          {{ schedulerSaving ? '保存中...' : '保存' }}
        </Button>
      </div>
    </div>

    <!-- Loading -->
    <div v-if="isLoading" class="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
      <Skeleton v-for="i in 6" :key="i" class="h-56 w-full rounded-lg" />
    </div>

    <!-- Empty -->
    <div
      v-else-if="!filteredAccounts.length"
      class="flex flex-col items-center justify-center py-16"
    >
      <div class="mb-3 flex h-12 w-12 items-center justify-center rounded-full bg-[hsl(var(--muted))]">
        <HardDrive class="h-6 w-6 text-[hsl(var(--muted-foreground))]" />
      </div>
      <p class="text-sm text-[hsl(var(--muted-foreground))]">
        {{ accountList.length ? '当前筛选条件下没有账号' : '暂无网盘账号' }}
      </p>
      <Button v-if="canWrite && !accountList.length" variant="outline" size="sm" class="mt-4" @click="openCreateSheet">
        <Plus class="mr-1 h-4 w-4" />
        添加第一个账号
      </Button>
    </div>

    <!-- Account grid -->
    <div v-else class="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
      <Card v-for="account in filteredAccounts" :key="account.id" class="overflow-hidden">
        <CardContent class="p-4">
          <!-- Top row (F-065 Brand DriveIcon + F-066 Priority Badge) -->
          <div class="flex items-start gap-3">
            <DriveIcon :code="account.drive_type" :name="getDriveTypeName(account.drive_type)" size="lg" />
            <div class="min-w-0 flex-1">
              <div class="flex items-center gap-1.5">
                <span class="truncate text-sm font-semibold text-[hsl(var(--foreground))]">{{ account.name }}</span>
                <span
                  v-if="account.is_default"
                  class="inline-flex shrink-0 items-center gap-0.5 rounded-full border border-amber-400/40 bg-amber-400/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-600 dark:text-amber-400"
                >
                  <Star class="h-2.5 w-2.5 fill-current" />
                  默认
                </span>
                <span
                  class="inline-flex shrink-0 items-center rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--muted)/.7)] px-1.5 py-0.5 text-[10px] font-medium tabular-nums text-[hsl(var(--muted-foreground))]"
                  title="自动选号与同资源多网盘聚合时的优先级（数字越小越优先）"
                >
                  P{{ account.priority ?? 100 }}
                </span>
                <span
                  v-if="account.config && account.config.dl2_weight !== undefined && account.config.dl2_weight !== null && Number(account.config.dl2_weight) !== 100"
                  class="inline-flex shrink-0 items-center rounded-full border px-1.5 py-0.5 text-[10px] font-medium tabular-nums"
                  :class="
                    Number(account.config.dl2_weight) === 0
                      ? 'border-amber-500/40 bg-amber-500/15 text-amber-700 dark:text-amber-300'
                      : 'border-sky-500/35 bg-sky-500/10 text-sky-700 dark:text-sky-300'
                  "
                  title="302 /dl2/ 多账号播放负载均衡权重（0 = 仅故障备胎）"
                >
                  {{ Number(account.config.dl2_weight) === 0 ? '仅备胎' : `W${account.config.dl2_weight}` }}
                </span>
              </div>
              <div class="truncate text-xs text-[hsl(var(--muted-foreground))]">
                <span>{{ account.profile?.nickname || account.profile?.username || '未命名账号' }}</span>
                · {{ getDriveTypeName(account.drive_type) }}
              </div>
              <div v-if="getAccountCapabilityPills(account).length" class="mt-1 flex flex-wrap items-center gap-1">
                <span
                  v-for="pill in getAccountCapabilityPills(account)"
                  :key="pill.label"
                  class="inline-flex items-center rounded-full border px-1.5 py-0.5 text-[10px] font-medium"
                  :class="pill.cls"
                  :title="pill.title"
                >
                  {{ pill.label }}
                </span>
              </div>
            </div>
            <div class="flex shrink-0 flex-col items-end gap-1">
              <div class="flex items-center gap-1.5">
                <span class="h-2 w-2 rounded-full" :class="getStatusMeta(account).dot" />
                <span class="text-xs" :class="getStatusMeta(account).text">{{ getStatusMeta(account).label }}</span>
              </div>
              <span
                v-if="formatCooldownLabel(account.cooldown_until)"
                class="inline-flex items-center rounded-full border border-amber-500/40 bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 dark:text-amber-300"
                title="该账号近期发生账号级错误，自动冷却中，期间任务将优先切换至同类型备用账号"
              >
                {{ formatCooldownLabel(account.cooldown_until) }}
              </span>
              <span
                v-else-if="(account.inflight || 0) > 0"
                class="inline-flex items-center rounded-full border border-sky-500/35 bg-sky-500/12 px-1.5 py-0.5 text-[10px] font-medium tabular-nums text-sky-700 dark:text-sky-300"
                title="当前并发执行中的任务数"
              >
                并发 {{ account.inflight }}
              </span>
            </div>
          </div>

          <!-- Capacity -->
          <div class="mt-3">
            <template v-if="account.total_space && account.total_space > 0">
              <div class="mb-1 flex items-center justify-between text-xs">
                <span class="text-[hsl(var(--muted-foreground))]">
                  {{ formatBytes(account.used_space) }} / {{ formatBytes(account.total_space) }}
                </span>
                <span :class="isWarning(account) ? 'font-medium text-red-500' : 'text-[hsl(var(--muted-foreground))]'">
                  {{ formatPercent(account.usage_ratio) }}
                </span>
              </div>
              <div class="h-1.5 w-full overflow-hidden rounded-full bg-[hsl(var(--muted))]">
                <div
                  class="h-full rounded-full transition-all"
                  :class="isWarning(account) ? 'bg-red-500' : 'bg-[hsl(var(--primary))]'"
                  :style="{ width: `${Math.min(100, Math.round((account.usage_ratio || 0) * 100))}%` }"
                />
              </div>
              <div class="mt-1 text-[10px] text-[hsl(var(--muted-foreground))]">预警阈值 {{ account.capacity_warning_threshold }}%</div>
            </template>
            <div
              v-else-if="account.profile?.capacity_supported === false || account.profile?.raw?.tv_only"
              class="rounded-xl border border-amber-500/30 bg-amber-500/10 px-2.5 py-2 text-[11px] leading-relaxed text-amber-700 dark:text-amber-300"
            >
              <div class="flex items-center justify-between gap-2">
                <span class="font-semibold">未获取网页 Cookie（TV 模式）</span>
                <div v-if="canWrite" class="flex shrink-0 items-center gap-2">
                  <button
                    v-if="account.drive_type === 'quark' || account.drive_type === 'uc'"
                    type="button"
                    class="font-semibold text-[hsl(var(--primary))] underline-offset-2 hover:underline cursor-pointer"
                    @click="openAuth(account, true)"
                  >
                    扫码登录
                  </button>
                  <button
                    type="button"
                    class="font-medium text-amber-700 underline-offset-2 hover:underline dark:text-amber-300 cursor-pointer"
                    @click="openEditSheet(account)"
                  >
                    手动补填
                  </button>
                </div>
              </div>
              <p class="mt-0.5 text-[10.5px] opacity-90">
                {{ account.profile?.capacity_reason || '无网页 Cookie 时无法查询容量、云端整理或 302 直链，请重新扫码或粘贴浏览器 Cookie。' }}
              </p>
            </div>
            <div v-else class="text-xs text-[hsl(var(--muted-foreground))]">容量：未知（可执行探测）</div>
          </div>

          <!-- lsdir cache (always reserve the line to keep cards aligned) -->
          <div class="mt-2 flex min-h-[16px] flex-wrap gap-x-3 gap-y-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
            <template v-if="account.has_302_path">
              <template v-if="getCardPathMeta(account).showSplit">
                <span class="truncate" :title="getCardPathMeta(account).fullTitle">
                  动态：{{ getCardPathMeta(account).dynamicPath || '-' }}
                </span>
                <span class="truncate text-[hsl(var(--foreground))]/80" :title="getCardPathMeta(account).fullTitle">
                  媒体库：{{ getCardPathMeta(account).staticPath }}
                </span>
                <span
                  v-if="getCardPathMeta(account).showExtraStrm"
                  class="truncate"
                  :title="getCardPathMeta(account).fullTitle"
                >
                  STRM：{{ getCardPathMeta(account).strmPath }}
                </span>
              </template>
              <template v-else>
                <span class="truncate" :title="getCardPathMeta(account).fullTitle">
                  缓存路径：{{ getCardPathMeta(account).dynamicPath || getCardPathMeta(account).strmPath || '-' }}
                </span>
                <span
                  v-if="getCardPathMeta(account).showExtraStrm"
                  class="truncate text-[hsl(var(--foreground))]/80"
                  :title="getCardPathMeta(account).fullTitle"
                >
                  STRM：{{ getCardPathMeta(account).strmPath }}
                </span>
              </template>
              <span>缓存文件：{{ account.lsdir_cache_file_total ?? 0 }}</span>
            </template>
            <span v-else aria-hidden="true">&nbsp;</span>
          </div>

          <!-- lsdir cache refresh status -->
          <div v-if="account.has_302_path && getCacheStatusMeta(account)" class="mt-1.5 flex items-center gap-1.5">
            <Badge variant="outline" :class="getCacheStatusMeta(account)!.className" :title="getCacheStatusMeta(account)!.title">
              <RefreshCw v-if="isCacheRefreshing(account)" class="mr-1 h-3 w-3 animate-spin" />
              <span class="max-w-[260px] truncate text-[10px]">{{ getCacheStatusMeta(account)!.label }}</span>
            </Badge>
          </div>

          <!-- footer meta -->
          <div class="mt-2 flex flex-wrap items-center justify-between gap-1 text-[11px] text-[hsl(var(--muted-foreground))]">
            <span>最近刷新：{{ formatDateTime(account.profile_updated_at || account.last_checked_at) }}</span>
            <span
              v-if="account.drive_type === '115' && account.life_cursor_ts"
              class="inline-flex items-center gap-1 text-[10px]"
              :class="account.life_in_web_fallback ? 'text-amber-600 dark:text-amber-400' : 'text-emerald-600 dark:text-emerald-400'"
              :title="`115 生活事件游标 · 通道：${account.life_in_web_fallback ? 'WebAPI 24h 兜底' : (account.life_active_channel === 'webapi' ? 'WebAPI' : 'ProAPI')}`"
            >
              <Activity class="h-3 w-3" />
              生活游标 {{ formatLifeCursorTs(account.life_cursor_ts) }} · {{ account.life_in_web_fallback ? 'Web兜底' : (account.life_active_channel === 'webapi' ? 'WebAPI' : 'ProAPI') }}
            </span>
            <span v-if="account.probe_fail_count" class="text-amber-600 dark:text-amber-400">失败 {{ account.probe_fail_count }} 次</span>
          </div>

          <!-- last error (BUG-034 / F-063: 异常或离线状态透出真实原因并支持一键查看诊断日志) -->
          <div
            v-if="(getStatusMeta(account).label === '异常' || getStatusMeta(account).label === '离线') && account.last_error"
            class="mt-2 flex items-center justify-between gap-2 rounded-lg border border-rose-500/25 bg-rose-500/5 px-2.5 py-1.5 text-xs text-rose-500"
          >
            <span class="truncate" :title="account.last_error">{{ account.last_error }}</span>
            <button
              type="button"
              class="shrink-0 font-medium underline underline-offset-2 hover:opacity-80 cursor-pointer"
              @click="openDiagLogs(account)"
            >
              查看原因
            </button>
          </div>

          <!-- Actions（UX-03：精简高频按钮，低频维护项收纳至「更多」展开条，避免 115 卡片按钮过载） -->
          <div class="mt-3 space-y-1.5 border-t border-[hsl(var(--border))] pt-3">
            <div class="flex flex-wrap items-center gap-1">
              <Button variant="ghost" size="sm" class="h-7 px-2 text-xs" :disabled="probingIds.has(account.id)" @click="handleProbe(account)">
                <Radar class="mr-1 h-3 w-3" :class="{ 'animate-spin': probingIds.has(account.id) }" />
                {{ probingIds.has(account.id) ? '探测中' : '探测' }}
              </Button>
              <Button v-if="canWrite" variant="ghost" size="sm" class="h-7 px-2 text-xs" @click="openAuth(account, supportsQrcodeAuth(account.drive_type) && account.drive_type !== 'cloud189', false)">
                <component :is="supportsQrcodeAuth(account.drive_type) ? QrCode : ShieldCheck" class="mr-1 h-3 w-3" />
                {{ supportsTvQrcodeAuth(account.drive_type) ? 'TV 扫码' : supportsFullQrcodeAuth(account.drive_type) ? '扫码/认证' : '认证' }}
              </Button>
              <Button
                v-if="canWrite && needsCloud189OpenToken(account)"
                variant="ghost"
                size="sm"
                class="h-7 px-2 text-xs text-amber-600 hover:text-amber-700 dark:text-amber-400"
                :disabled="openTokenIds.has(account.id)"
                title="天翼 302 播放令牌待获取，点击通过独立短信二次校验获取且不影响扫码会话"
                @click="handleStartOpenToken(account)"
              >
                <ShieldCheck class="mr-1 h-3 w-3" />
                {{ openTokenIds.has(account.id) ? '获取中' : '302 令牌' }}
              </Button>
              <Button
                v-if="canWrite && account.has_302_path"
                variant="ghost"
                size="sm"
                class="h-7 px-2 text-xs"
                :disabled="isCacheRefreshing(account)"
                @click="openCacheDialog(account)"
              >
                <Database class="mr-1 h-3 w-3" :class="{ 'animate-pulse': isCacheRefreshing(account) }" />
                {{ isCacheRefreshing(account) ? '刷新中' : '刷新缓存' }}
              </Button>
              <Button
                v-if="account.drive_type === '115'"
                variant="ghost"
                size="sm"
                class="h-7 px-2 text-xs text-teal-600 hover:text-teal-700 dark:text-teal-400"
                title="打开 115 生活事件诊断与秒级增量控制台（支持一键体检、回溯补同步与实时流水）"
                @click="open115LifeDialog(account)"
              >
                <Activity class="mr-1 h-3 w-3" />
                生活事件
              </Button>
              <Button
                v-if="account.enabled"
                variant="ghost"
                size="sm"
                class="h-7 px-2 text-xs"
                title="浏览网盘文件、安全移入回收站或从回收站还原"
                @click="openFileTrashDialog(account)"
              >
                <FolderOpen class="mr-1 h-3 w-3" />
                文件
              </Button>
              <Button
                variant="ghost"
                size="sm"
                class="h-7 px-2 text-xs text-[hsl(var(--muted-foreground))]"
                :title="expandedMoreCardIds.has(account.id) ? '收起更多操作' : '展开签到、日志、启停等更多操作'"
                @click="toggleCardMoreActions(account.id)"
              >
                {{ expandedMoreCardIds.has(account.id) ? '收起' : '更多' }}
              </Button>
              <div class="flex-1" />
              <Button v-if="canWrite" variant="ghost" size="sm" class="h-7 px-2 text-xs" title="编辑账号" @click="openEditSheet(account)">
                <Pencil class="h-3 w-3" />
              </Button>
              <Button v-if="canWrite" variant="ghost" size="sm" class="h-7 px-2 text-xs text-red-500 hover:text-red-600" title="删除账号" @click="openDeleteDialog(account)">
                <Trash2 class="h-3 w-3" />
              </Button>
            </div>
            <div
              v-if="expandedMoreCardIds.has(account.id)"
              class="flex flex-wrap items-center gap-1 rounded-lg bg-[hsl(var(--muted)/0.35)] px-1.5 py-1"
            >
              <Button variant="ghost" size="sm" class="h-7 px-2 text-xs" :disabled="signingIds.has(account.id)" @click="handleSignIn(account)">
                <CalendarCheck class="mr-1 h-3 w-3" />
                {{ signingIds.has(account.id) ? '签到中' : '签到' }}
              </Button>
              <Button
                variant="ghost"
                size="sm"
                class="h-7 px-2 text-xs"
                title="查看该网盘账号最近的签到、探测、缓存与变更日志"
                @click="openDiagLogs(account)"
              >
                <ScrollText class="mr-1 h-3 w-3" />
                日志
              </Button>
              <Button
                v-if="canWrite && supportsSmsLoginAuth(account.drive_type)"
                variant="ghost"
                size="sm"
                class="h-7 px-2 text-xs text-sky-600 hover:text-sky-700 dark:text-sky-400"
                title="使用手机号 + 短信验证码一键登录（支持天翼 189 / 移动 139 / 光鸭）"
                @click="openAuth(account, false, true)"
              >
                <Smartphone class="mr-1 h-3 w-3" />
                短信登录
              </Button>
              <Button
                v-if="canWrite && account.enabled && account.drive_type === '115'"
                variant="ghost"
                size="sm"
                class="h-7 px-2 text-xs text-emerald-600 hover:text-emerald-700 dark:text-emerald-400"
                :disabled="lifeDeltaIds.has(account.id)"
                title="立即拉取 115 生活事件增量并联动 STRM"
                @click="handle115LifeDelta(account)"
              >
                <Zap class="mr-1 h-3 w-3" :class="{ 'animate-pulse': lifeDeltaIds.has(account.id) }" />
                {{ lifeDeltaIds.has(account.id) ? '同步中' : '快捷增量' }}
              </Button>
              <Button v-if="canWrite" variant="ghost" size="sm" class="h-7 px-2 text-xs" @click="handleToggleStatus(account)">
                <Power class="mr-1 h-3 w-3" />
                {{ account.enabled ? '禁用' : '启用' }}
              </Button>
              <Button v-if="canWrite && !account.is_default" variant="ghost" size="sm" class="h-7 px-2 text-xs" @click="handleSetDefault(account)">
                <Star class="mr-1 h-3 w-3" />
                设为默认
              </Button>
            </div>
          </div>
        </CardContent>
      </Card>
    </div>

    <!-- Sheet -->
    <DriveAccountSheet
      :open="sheetOpen"
      :edit-account="editingAccount"
      :drive-types="driveTypesList"
      :submitting="submitting"
      @close="closeSheet"
      @save="handleSave"
    />

    <!-- Auth dialog -->
    <DriveAccountAuthDialog
      :open="authDialog.open"
      :account-id="authDialog.accountId"
      :account-name="authDialog.accountName"
      :drive-type="authDialog.driveType"
      :initial-challenge="authDialog.challenge"
      :start-qrcode="authDialog.startQrcode"
      :start-sms="authDialog.startSms"
      @close="closeAuthDialog"
      @success="handleAuthSuccess"
    />

    <!-- Delete dialog -->
    <AlertDialog :open="deleteDialogOpen" @update:open="(v: boolean) => { if (!v) { deleteDialogOpen = false; deletingAccount = null } }">
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>确认删除</AlertDialogTitle>
          <AlertDialogDescription>
            删除后不可恢复：该账号的配置、容量快照与相关状态信息将被永久移除。
          </AlertDialogDescription>
        </AlertDialogHeader>
        <div v-if="deletingAccount" class="space-y-2 rounded-lg border border-[hsl(var(--border))] p-3 text-sm">
          <div class="flex items-center justify-between">
            <span class="text-[hsl(var(--muted-foreground))]">账号名</span>
            <span class="font-medium text-[hsl(var(--foreground))]">{{ deletingAccount.name }}</span>
          </div>
          <div class="flex items-center justify-between">
            <span class="text-[hsl(var(--muted-foreground))]">网盘类型</span>
            <span class="text-[hsl(var(--foreground))]">{{ getDriveTypeName(deletingAccount.drive_type) }}</span>
          </div>
          <div class="flex items-center justify-between">
            <span class="text-[hsl(var(--muted-foreground))]">状态</span>
            <div class="flex items-center gap-1.5">
              <Badge :variant="deletingAccount.enabled ? 'default' : 'secondary'" class="px-1.5 py-0 text-[10px]">
                {{ deletingAccount.enabled ? '启用' : '禁用' }}
              </Badge>
              <Badge v-if="deletingAccount.is_default" variant="secondary" class="px-1.5 py-0 text-[10px]">默认</Badge>
            </div>
          </div>
        </div>
        <div v-if="deleteRefsLoading" class="text-xs text-[hsl(var(--muted-foreground))]">正在检查关联配置引用...</div>
        <div
          v-else-if="deleteRefsTotal > 0"
          class="space-y-2 rounded-lg border border-amber-500/40 bg-amber-500/10 p-3 text-xs text-amber-700 dark:text-amber-300"
        >
          <div class="font-semibold">该账号仍被以下 {{ deleteRefsTotal }} 处配置引用：</div>
          <div class="flex flex-wrap gap-1.5">
            <span
              v-for="(cnt, label) in deleteRefs"
              :key="label"
              v-show="cnt > 0"
              class="rounded-full bg-amber-500/15 px-2 py-0.5 font-medium"
            >
              {{ label }}：{{ cnt }}
            </span>
          </div>
          <label class="mt-1 flex items-center gap-2 cursor-pointer text-[hsl(var(--foreground))]">
            <input v-model="deleteForceConfirm" type="checkbox" class="h-4 w-4 rounded accent-amber-600" />
            <span>我了解，删除账号时将自动停用以上关联配置（不会删除网盘或本地文件）</span>
          </label>
        </div>
        <AlertDialogFooter>
          <AlertDialogCancel @click="deleteDialogOpen = false; deletingAccount = null">取消</AlertDialogCancel>
          <Button
            variant="destructive"
            :disabled="deleting || deleteRefsLoading || (deleteRefsTotal > 0 && !deleteForceConfirm)"
            @click="confirmDelete"
          >
            {{ deleting ? '删除中...' : (deleteRefsTotal > 0 ? '确认停用并删除' : '删除') }}
          </Button>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>

    <!-- F-063: 网盘账号日志居中宽弹窗（最近 30 条 + 筛选 + 底部跳转运行日志中心） -->
    <Teleport to="body">
      <div
        v-if="diagDialog.open"
        role="dialog"
        aria-modal="true"
        class="fixed inset-0 z-[82] flex items-end justify-center modal-backdrop p-2  sm:items-center sm:p-5"
        @click.self="diagDialog.open = false"
      >
        <div class="modal-surface relative flex max-h-[91dvh] w-full max-w-3xl flex-col overflow-hidden rounded-[24px] sm:max-h-[88dvh] sm:rounded-[28px]">
          <!-- 弹窗头 -->
          <div class="flex items-start justify-between gap-3 border-b border-[hsl(var(--border)/0.45)] px-5 py-4">
            <div class="min-w-0">
              <div class="flex items-center gap-2">
                <span class="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-xl bg-[hsl(var(--primary)/0.14)] text-[hsl(var(--primary))] ring-1 ring-[hsl(var(--primary)/0.22)]">
                  <ScrollText class="h-3.5 w-3.5" />
                </span>
                <h3 class="truncate text-[15px] font-semibold tracking-tight text-[hsl(var(--foreground))] sm:text-base">
                  账号日志 · {{ diagDialog.account?.name }}
                </h3>
                <Badge v-if="diagDialog.account" variant="secondary" class="text-[10px]">
                  {{ diagDialog.account.drive_type }}
                </Badge>
              </div>
              <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">
                展示该账号最近的签到、探测、缓存刷新、凭据变更与 302 冷却记录（敏感凭据已自动脱敏）。
              </p>
            </div>
            <div class="flex shrink-0 items-center gap-1.5">
              <Button variant="outline" size="sm" class="h-7 rounded-full px-2.5 text-xs" :disabled="diagDialog.loading" @click="loadDiagLogs">
                <RefreshCw class="h-3.5 w-3.5" :class="{ 'animate-spin': diagDialog.loading }" />
              </Button>
              <button
                type="button"
                class="shrink-0 rounded-full border border-[hsl(var(--border)/0.45)] bg-[hsl(var(--background)/0.45)] p-1.5 text-[hsl(var(--muted-foreground))] backdrop-blur-md transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] active:scale-95 cursor-pointer"
                aria-label="关闭"
                @click="diagDialog.open = false"
              >
                <X class="h-4 w-4" />
              </button>
            </div>
          </div>

          <!-- 筛选胶囊 + 当前最近异常提示 -->
          <div class="space-y-2.5 border-b border-[hsl(var(--border))] px-5 py-3">
            <div class="flex flex-wrap items-center gap-1.5 text-xs">
              <button
                v-for="tab in ([
                  { key: 'all', label: '全部' },
                  { key: 'sign_in', label: '签到' },
                  { key: 'probe', label: '探测' },
                  { key: 'refresh_cache', label: '缓存' },
                  { key: 'config', label: '配置变更' },
                  { key: 'failed', label: '仅看失败' },
                ] as Array<{ key: AccountLogFilter; label: string }>)"
                :key="tab.key"
                type="button"
                class="rounded-full border px-2.5 py-0.5 transition-colors cursor-pointer"
                :class="
                  diagDialog.filter === tab.key
                    ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.14)] font-medium text-[hsl(var(--primary))]'
                    : 'border-[hsl(var(--border))] bg-[hsl(var(--background))] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
                "
                @click="changeDiagFilter(tab.key)"
              >
                {{ tab.label }}
              </button>
              <span class="ml-auto text-[11px] text-[hsl(var(--muted-foreground))]">共 {{ diagDialog.total }} 条</span>
            </div>

            <div
              v-if="diagDialog.account?.last_error"
              class="rounded-lg border border-rose-500/30 bg-rose-500/10 p-2.5 text-xs text-rose-600 dark:text-rose-300"
            >
              <div class="font-semibold">当前账号最近异常</div>
              <div class="mt-0.5 break-all">{{ diagDialog.account.last_error }}</div>
            </div>
          </div>

          <!-- 日志列表 -->
          <div class="flex-1 overflow-y-auto px-5 py-4 space-y-2.5 text-xs">
            <div v-if="diagDialog.loading" class="py-10 text-center text-[hsl(var(--muted-foreground))]">
              正在加载网盘账号日志...
            </div>
            <div v-else-if="!diagDialog.logs.length" class="py-10 text-center text-[hsl(var(--muted-foreground))]">
              暂无符合条件的日志记录（执行签到、探测、刷新缓存或修改配置后会自动记录）。
            </div>
            <div
              v-for="log in diagDialog.logs"
              :key="log.id"
              class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background)/0.6)] p-3 space-y-1.5"
            >
              <div class="flex items-center justify-between gap-2">
                <div class="flex items-center gap-1.5 flex-wrap">
                  <span class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[11px] font-medium text-[hsl(var(--foreground))]">
                    {{ driveLogActionLabel(log.action) }}
                  </span>
                  <span
                    class="rounded-full px-2 py-0.5 text-[10px] font-medium"
                    :class="
                      log.status === 'success'
                        ? 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400'
                        : log.status === 'skipped'
                          ? 'bg-amber-500/15 text-amber-600 dark:text-amber-400'
                          : 'bg-rose-500/15 text-rose-600 dark:text-rose-400'
                    "
                  >
                    {{ log.status === 'success' ? '成功' : log.status === 'skipped' ? '跳过' : '失败' }}
                  </span>
                  <span v-if="log.trigger" class="text-[10px] text-[hsl(var(--muted-foreground))]">
                    触发：{{ log.trigger }}
                  </span>
                </div>
                <span class="shrink-0 text-[10px] text-[hsl(var(--muted-foreground))]">
                  {{ formatDateTime(log.created_at) }}
                </span>
              </div>

              <div class="leading-relaxed text-[hsl(var(--foreground))] break-all">
                {{ log.summary || log.message || '-' }}
              </div>

              <div
                v-if="log.error_message && (!log.summary || !log.summary.includes(log.error_message))"
                class="rounded border border-rose-500/25 bg-rose-500/8 px-2 py-1 text-[11px] text-rose-600 dark:text-rose-300 break-all"
              >
                {{ log.error_message }}
              </div>

              <div v-if="log.detail" class="pt-0.5">
                <button
                  type="button"
                  class="inline-flex items-center gap-1 text-[11px] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                  @click="diagDialog.expandedId = diagDialog.expandedId === log.id ? null : log.id"
                >
                  <ChevronDown
                    class="h-3 w-3 transition-transform"
                    :class="{ 'rotate-180': diagDialog.expandedId === log.id }"
                  />
                  {{ diagDialog.expandedId === log.id ? '收起脱敏详情' : '查看脱敏详情' }}
                </button>
                <pre
                  v-if="diagDialog.expandedId === log.id"
                  class="mt-1.5 max-h-44 overflow-auto rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] p-2 font-mono text-[10.5px] leading-relaxed text-[hsl(var(--foreground))]"
                >{{ typeof log.detail === 'string' ? log.detail : JSON.stringify(log.detail, null, 2) }}</pre>
              </div>
            </div>
          </div>

          <!-- 抽屉底部：一键跳转运行日志中心查看全部 -->
          <div class="flex items-center justify-between gap-2 border-t border-[hsl(var(--border))] px-5 py-3.5">
            <Button variant="outline" size="sm" @click="jumpToAllDriveLogs(diagDialog.account)">
              <ExternalLink class="mr-1.5 h-3.5 w-3.5" />
              在运行日志中心查看全部
            </Button>
            <Button size="sm" variant="ghost" @click="diagDialog.open = false">关闭</Button>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- F-078: Cloud Drive File Browser & Audited Recycle Bin -->
    <DriveFileTrashDialog
      :open="fileTrashDialog.open"
      :account-id="fileTrashDialog.account?.id ?? null"
      :account-name="fileTrashDialog.account?.name || ''"
      :drive-type="fileTrashDialog.account?.drive_type || ''"
      :can-write="canWrite"
      @close="fileTrashDialog.open = false"
    />

    <!-- v2.48.1: 115 Life Events Diagnostic & Event Stream Modal -->
    <Cloud115LifeDialog
      :open="lifeDialog.open"
      :account-id="lifeDialog.account?.id ?? null"
      :account-name="lifeDialog.account?.name || ''"
      :can-write="canWrite"
      @update:open="(v: boolean) => { lifeDialog.open = v; if (!v) lifeDialog.account = null }"
      @synced="invalidateAccounts"
      @open-edit="() => { const acc = lifeDialog.account; lifeDialog.open = false; if (acc) openEditSheet(acc) }"
    />

    <!-- Cache refresh dialog -->
    <AlertDialog :open="cacheDialogOpen" @update:open="(v: boolean) => { if (!v) { cacheDialogOpen = false; cacheDialogAccount = null } }">
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle class="flex items-center gap-2">
            <AlertTriangle class="h-4 w-4 text-amber-500" />
            刷新 lsdir 缓存
          </AlertDialogTitle>
          <AlertDialogDescription>
            是否同时重扫静态媒体库目录？默认只刷新动态目录；只有确认后才会强制重新扫描静态大库。
            <span v-if="cacheDialogAccount" class="mt-1.5 block text-[11px] font-mono text-[hsl(var(--foreground))]/85">
              动态目录：{{ cacheDialogAccount.lsdir_cache_base_path || '-' }}
              <template v-if="cacheDialogAccount.lsdir_cache_static_base_path">
                ｜ 静态媒体库：{{ cacheDialogAccount.lsdir_cache_static_base_path }}
              </template>
            </span>
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel @click="cacheDialogOpen = false; cacheDialogAccount = null">取消</AlertDialogCancel>
          <Button variant="outline" size="sm" @click="confirmCacheRefresh(false)">仅刷新动态缓存</Button>
          <Button size="sm" @click="confirmCacheRefresh(true)">含静态媒体库重扫</Button>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  </div>
</template>
