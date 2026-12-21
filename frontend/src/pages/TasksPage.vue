<script setup lang="ts">
import { ref, reactive, computed, watch, nextTick, onMounted, onBeforeUnmount, defineAsyncComponent } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useQueryClient } from '@tanstack/vue-query'
import { batchDramaTasksAction, cloneTask, updateTask } from '@/api/tasks'
import { fetchDramaProgressSummary, fetchOfflineTasks, type DramaProgressItem, type DramaProgressSummaryResult } from '@/api/opsCenter'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Skeleton } from '@/components/ui/skeleton'
import {
  AlertDialog,
  AlertDialogContent,
  AlertDialogHeader,
  AlertDialogFooter,
  AlertDialogTitle,
  AlertDialogDescription,
  AlertDialogAction,
  AlertDialogCancel,
} from '@/components/ui/alert-dialog'
import {
  Plus, Search, Film, Play, Wrench, Square, Camera,
  HardDrive, User, X, CalendarCheck, Magnet, LayoutGrid, List, CheckSquare, Trash2, Power,
  SlidersHorizontal, ChevronDown, Filter, ArrowUpRight,
} from 'lucide-vue-next'
import TaskCard from '@/components/business/drama/TaskCard.vue'
import DramaProgressSummaryItem from '@/components/business/drama/DramaProgressSummaryItem.vue'
import TaskListRow from '@/components/business/drama/TaskListRow.vue'
import TaskExecutionLogDialog from '@/components/business/drama/TaskExecutionLogDialog.vue'
import ResourceSearchDialog from '@/components/business/drama/ResourceSearchDialog.vue'
import OfflineTasksSection from '@/components/business/drama/OfflineTasksSection.vue'
import DramaSchedulerModal from '@/components/business/drama/DramaSchedulerModal.vue'
import OfflineAdFilterModal from '@/components/business/drama/OfflineAdFilterModal.vue'
import DramaTaskLauncher from '@/components/business/drama/DramaTaskLauncher.vue'
import PageHeader from '@/components/ui/page-header/PageHeader.vue'
import PageFrame from '@/components/ui/page-frame/PageFrame.vue'
import type { TaskSuggestionItem } from '@/types/resourceSearch'
import { DRIVE_ACCOUNT_READ, TASK_RUN, TASK_WRITE } from '@/constants/permissions'
import { useAuthStore } from '@/stores/auth'
import { useTasksQuery, useTaskSchedulerSettingQuery } from '@/hooks/queries/tasks'
import { useSaveRuleConfigQuery } from '@/hooks/queries/settings'
import { patchSaveRuleConfig } from '@/api/systemSettings'
import {
  TASKS_SORT_MODE_KEY,
  isValidTaskSortMode,
  readInitialTaskSortMode,
  sortDramaTasks,
  type TaskSortMode,
} from '@/utils/taskSort'
import {
  useDeleteTaskMutation,
  useSetTaskStatusMutation,
  useRepairBannedMutation,
  useStopCompletedMutation,
  useSyncSnapshotsMutation,
  useUpdateSchedulerMutation,
  useRunAllTasksMutation,
} from '@/hooks/mutations/tasks'
import { useToast } from '@/composables/useToast'
import { useUiPreferences } from '@/composables/useUiPreferences'
import { useRangeSelection } from '@/composables/useRangeSelection'
import { useDramaTaskLauncher } from '@/composables/useDramaTaskLauncher'
import type { TaskItem } from '@/types/tasks'
import { useDriveAccountsQuery } from '@/hooks/queries/extensions'
import { getDriveTypeLabel } from '@/utils/driveType'
import { resolveTaskAccount, type ResolvedTaskAccount } from '@/utils/taskAccount'

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const canWriteTask = computed(() => auth.permissions.includes(TASK_WRITE))
const canRunTask = computed(() => auth.permissions.includes(TASK_RUN))
const canReadDriveAccounts = computed(() => auth.permissions.includes(DRIVE_ACCOUNT_READ))
const queryClient = useQueryClient()
const { toast } = useToast()
const { prefs: uiPrefs, syncedFromServer: uiPrefsSynced, patchPrefs: patchUiPrefs } = useUiPreferences()
const launcher = useDramaTaskLauncher()

const SlotCutoverDialog = defineAsyncComponent(() => import('@/components/business/drama/SlotCutoverDialog.vue'))
const cutoverTarget = ref<TaskItem | null>(null)
const execLogDialogOpen = ref(false)
const execLogTarget = ref<TaskItem | null>(null)
function handleOpenExecLogs(task: TaskItem) {
  execLogTarget.value = task
  execLogDialogOpen.value = true
}

// 兼容旧书签：/tasks?tab=magnet 或 /tasks?tab=offline&sub=subs 平滑跳转至「自动订阅 → 115 磁力」
function redirectLegacyMagnetRoute(qTab: unknown, qSub: unknown): boolean {
  const t = String(qTab || '')
  const s = String(qSub || '')
  if (t === 'magnet' || (t === 'offline' && s === 'subs')) {
    void router.replace({ path: '/subscriptions', query: { source: 'magnet' } })
    return true
  }
  return false
}

const offlineExpanded = ref(String(route.query.tab || '') === 'offline')
const offlineSectionEl = ref<HTMLElement | null>(null)
const offlineSummary = reactive({ total: 0, active: 0, loaded: false })
const schedulerModalOpen = ref(false)
const adFilterModalOpen = ref(false)

function scrollToOfflineSection() {
  void nextTick(() => {
    offlineSectionEl.value?.scrollIntoView({ behavior: 'smooth', block: 'start' })
  })
}

async function peekOfflineSummary() {
  try {
    const res = await fetchOfflineTasks()
    const list = res.items || []
    const active = list.filter((it) => {
      const st = String(it.offline_state?.status || 'pending').toLowerCase()
      return st === 'pending' || st === 'downloading' || st === 'running' || st === 'submitted'
    }).length
    offlineSummary.total = list.length
    offlineSummary.active = active
    offlineSummary.loaded = true
    if (active > 0) {
      offlineExpanded.value = true
    }
  } catch {
    // 静默兜底，展开离线区时由子组件报错
  }
}

function handleOfflineUpdated(summary: { total: number; active: number }) {
  offlineSummary.total = summary.total
  offlineSummary.active = summary.active
  offlineSummary.loaded = true
}

const searchQuery = ref(String(route.query.q || ''))
watch(
  () => [route.query.tab, route.query.sub],
  ([t, s]) => {
    if (redirectLegacyMagnetRoute(t, s)) return
    if (String(t || '') === 'offline') {
      offlineExpanded.value = true
      scrollToOfflineSection()
    }
  },
)
watch(
  () => route.query.q,
  (val) => {
    const q = String(val || '')
    if (q) searchQuery.value = q
  },
)

const selectedCategory = ref<'' | TaskCategory>('')
const onlyBroken = ref(false)
const selectedDriveType = ref('')
const selectedAccountName = ref('')

function applyRouteBrokenFilter(filterVal: unknown, categoryVal: unknown) {
  const f = String(filterVal || '').trim().toLowerCase()
  const c = String(categoryVal || '').trim().toLowerCase()
  if (f === 'broken' || c === 'broken') {
    selectedCategory.value = 'active'
    onlyBroken.value = true
  }
}
applyRouteBrokenFilter(route.query.filter, route.query.category)
watch(
  () => [route.query.filter, route.query.category],
  ([f, c]) => {
    applyRouteBrokenFilter(f, c)
  },
)
const showProgressBoard = ref(false)
const dramaProgress = ref<DramaProgressSummaryResult | null>(null)
const dramaProgressById = computed(() => {
  const map = new Map<number, DramaProgressItem>()
  for (const item of dramaProgress.value?.items || []) {
    map.set(item.id, item)
  }
  return map
})

const TASKS_VIEW_MODE_KEY = 'cloudautostrm_tasks_view_mode'
function readInitialViewMode(): 'card' | 'list' {
  try {
    return localStorage.getItem(TASKS_VIEW_MODE_KEY) === 'list' ? 'list' : 'card'
  } catch {
    return 'card'
  }
}
const viewMode = ref<'card' | 'list'>(readInitialViewMode())
const sortMode = ref<TaskSortMode>(readInitialTaskSortMode())

function saveLocalTaskViewPrefs(vm: 'card' | 'list', sm: TaskSortMode) {
  try {
    localStorage.setItem(TASKS_VIEW_MODE_KEY, vm)
    localStorage.setItem(TASKS_SORT_MODE_KEY, sm)
  } catch {
    // 忽略隐私模式存储限制
  }
}

function setViewMode(mode: 'card' | 'list') {
  viewMode.value = mode
  saveLocalTaskViewPrefs(mode, sortMode.value)
  void patchUiPrefs({ task_view_prefs: { view_mode: mode, sort_mode: sortMode.value } })
}

function setSortMode(mode: TaskSortMode) {
  sortMode.value = mode
  saveLocalTaskViewPrefs(viewMode.value, mode)
  void patchUiPrefs({ task_view_prefs: { view_mode: viewMode.value, sort_mode: mode } })
}

watch(
  () => [uiPrefsSynced.value, uiPrefs.task_view_prefs] as const,
  ([synced, remote]) => {
    if (!synced || !remote || typeof remote !== 'object') return
    const nextView = remote.view_mode === 'list' ? 'list' : remote.view_mode === 'card' ? 'card' : null
    const nextSort = isValidTaskSortMode(remote.sort_mode) ? remote.sort_mode : null
    if (nextView && nextView !== viewMode.value) {
      viewMode.value = nextView
    }
    if (nextSort && nextSort !== sortMode.value) {
      sortMode.value = nextSort
    }
    if (nextView || nextSort) {
      saveLocalTaskViewPrefs(viewMode.value, sortMode.value)
    }
  },
  { immediate: true, deep: true },
)

// 批量管理多选模式（默认关闭，平时零勾选框干扰；Esc 退出，Shift 区间连选）
const batchMode = ref(false)
const { selected: selectedTaskSet, ids: selectedTaskIds, toggle: toggleTask, replace: replaceSelection } =
  useRangeSelection(() => groupedTasks.value.flatMap(group => group.tasks.map(task => task.id)))
const batchBusy = ref(false)
const batchDeleteDialogOpen = ref(false)

// 失效任务一键重搜换链弹窗状态
const replaceLinkDialogOpen = ref(false)
const replaceLinkTarget = ref<TaskItem | null>(null)

function toggleBatchMode() {
  batchMode.value = !batchMode.value
  if (!batchMode.value) replaceSelection()
}

function handleToggleSelectTask(task: TaskItem, ev: MouseEvent) {
  toggleTask(task.id, ev)
}

function selectAllFilteredTasks() {
  const ids = filteredTasks.value.map((t) => t.id)
  const allSel = ids.length > 0 && ids.every((id) => selectedTaskSet.value.has(id))
  replaceSelection(allSel ? [] : ids)
}

function selectTasksByPreset(preset: 'ended' | 'disabled' | 'broken') {
  replaceSelection(filteredTasks.value
    .filter((t) => {
      if (preset === 'ended') return getTaskCategory(t) === 'ended'
      if (preset === 'disabled') return !t.enabled
      return Boolean(t.shareurl_ban)
    })
    .map((t) => t.id))
}

async function executeBatchTasks(action: 'enable' | 'pause' | 'delete') {
  if (!selectedTaskIds.value.length || batchBusy.value) return
  batchBusy.value = true
  try {
    const res = await batchDramaTasksAction(action, selectedTaskIds.value)
    await queryClient.invalidateQueries({ queryKey: ['tasks'] })
    const failedIds = (res.failed || []).map((f) => f.id)
    const labelMap = { enable: '启用', pause: '暂停', delete: '删除' }
    if (failedIds.length === 0) {
      toast.success(`批量${labelMap[action]}成功：共 ${res.ok_ids.length} 个任务`)
      replaceSelection()
      if (action === 'delete') batchDeleteDialogOpen.value = false
    } else {
      toast.info(`批量${labelMap[action]}完成：成功 ${res.ok_ids.length} 个，失败 ${failedIds.length} 个（已保留失败项勾选方便重试）`)
      replaceSelection(failedIds)
      batchDeleteDialogOpen.value = false
    }
  } catch (e: any) {
    toast.error(e?.response?.data?.message || e?.message || '批量操作失败')
  } finally {
    batchBusy.value = false
  }
}

function handleOpenReplaceLink(task: TaskItem) {
  replaceLinkTarget.value = task
  replaceLinkDialogOpen.value = true
}

async function handleSelectReplacementLink(item: TaskSuggestionItem) {
  const target = replaceLinkTarget.value
  if (!target || !item.shareurl) return
  try {
    await updateTask(target.id, { shareurl: item.shareurl })
    await queryClient.invalidateQueries({ queryKey: ['tasks'] })
    toast.success(`已为「${target.taskname}」替换为新分享链接（保留原保存目录与追更进度）`)
    replaceLinkDialogOpen.value = false
    replaceLinkTarget.value = null
  } catch (e: any) {
    toast.error(e?.response?.data?.message || e?.message || '替换分享链接失败')
  }
}

function handleTasksKeydown(e: KeyboardEvent) {
  if (
    e.key === 'Escape'
    && batchMode.value
    && !batchDeleteDialogOpen.value
    && !replaceLinkDialogOpen.value
    && !schedulerModalOpen.value
    && !adFilterModalOpen.value
  ) {
    batchMode.value = false
    replaceSelection()
  }
}

let progressRequest = 0
async function loadDramaProgress() {
  const request = ++progressRequest
  try {
    const summary = await fetchDramaProgressSummary()
    if (request === progressRequest) dramaProgress.value = summary
  } catch {
    // 非阻断视图
  }
}

function handleQualityFlushed() {
  void loadDramaProgress()
}

onMounted(() => {
  if (redirectLegacyMagnetRoute(route.query.tab, route.query.sub)) return
  if (String(route.query.tab || '') === 'offline') {
    scrollToOfflineSection()
  }
  window.addEventListener('keydown', handleTasksKeydown)
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', handleTasksKeydown)
})

// Delete confirm state
const deleteDialogOpen = ref(false)
const taskToDelete = ref<TaskItem | null>(null)

// Queries
const syncMutation = useSyncSnapshotsMutation()
const { data: tasks, isLoading } = useTasksQuery(undefined, true)
// 卡片和列表也依赖汇总中的扫描状态，不依赖进度面板是否展开。
watch(tasks, list => {
  // 手动刷新会等任务列表更新后再读取一次进度。
  if (syncMutation.isPending.value) return
  if (list?.some(task => task.task_type === 'drama')) void loadDramaProgress()
}, { immediate: true })
const { data: schedulerData } = useTaskSchedulerSettingQuery()
const { data: saveRuleData } = useSaveRuleConfigQuery()
const { data: driveAccounts } = useDriveAccountsQuery(() => canReadDriveAccounts.value)

const hasCloud115Account = computed(() =>
  (driveAccounts.value || []).some((a) => ['115', 'cloud115'].includes(String(a.drive_type || '').toLowerCase())),
)
const isOfflineTabExplicit = computed(() => String(route.query.tab || '') === 'offline')
const showOfflinePanel = computed(
  () =>
    hasCloud115Account.value ||
    isOfflineTabExplicit.value ||
    !canReadDriveAccounts.value ||
    offlineSummary.total > 0,
)

let offlinePeekInFlight = false
watch(
  [canReadDriveAccounts, () => driveAccounts.value, () => route.query.tab],
  ([canRead, accounts, tab]) => {
    if (offlineSummary.loaded || offlinePeekInFlight) return
    const explicitOffline = String(tab || '') === 'offline'
    if (!canRead || explicitOffline) {
      offlinePeekInFlight = true
      void peekOfflineSummary().finally(() => {
        offlinePeekInFlight = false
      })
      return
    }
    if (accounts === undefined) return
    const has115 = accounts.some((a) => ['115', 'cloud115'].includes(String(a.drive_type || '').toLowerCase()))
    if (has115) {
      offlinePeekInFlight = true
      void peekOfflineSummary().finally(() => {
        offlinePeekInFlight = false
      })
    }
  },
  { immediate: true },
)

watch(
  () => auth.user?.id ?? null,
  (uid, prev) => {
    if (prev !== undefined && uid !== prev) {
      offlineSummary.total = 0
      offlineSummary.active = 0
      offlineSummary.loaded = false
    }
  },
)
const skipTransferred = ref(false)
const savingSkipTransferred = ref(false)
watch(
  () => saveRuleData.value,
  (val) => {
    if (val) skipTransferred.value = Boolean(val.enable_skip_transferred_history)
  },
  { immediate: true },
)

async function handleToggleSkipTransferred(nextVal: boolean) {
  if (!canWriteTask.value || savingSkipTransferred.value) return
  const prev = skipTransferred.value
  skipTransferred.value = nextVal
  savingSkipTransferred.value = true
  try {
    await patchSaveRuleConfig({ enable_skip_transferred_history: nextVal })
    queryClient.invalidateQueries({ queryKey: ['system-settings', 'save-rules'] })
    toast.success(nextVal ? '已开启「跳过已转存历史」' : '已关闭「跳过已转存历史」')
  } catch (e: any) {
    skipTransferred.value = prev
    toast.error(e?.response?.data?.message || e?.message || '更新转存策略失败')
  } finally {
    savingSkipTransferred.value = false
  }
}

// Mutations
const deleteMutation = useDeleteTaskMutation()
const statusMutation = useSetTaskStatusMutation()
const repairMutation = useRepairBannedMutation()
const stopMutation = useStopCompletedMutation()
const schedulerMutation = useUpdateSchedulerMutation()
const runAllMutation = useRunAllTasksMutation()

// Scheduler form snapshot
const schedulerForm = reactive({
  enabled: false,
  crontab: '',
  timezone: 'Asia/Shanghai',
})

watch(
  () => schedulerData.value,
  (val) => {
    if (val) {
      schedulerForm.enabled = val.enabled
      schedulerForm.crontab = val.crontab || ''
      schedulerForm.timezone = val.timezone || 'Asia/Shanghai'
    }
  },
  { immediate: true },
)

// --- Task categorization: 进行中 > 已完结 > 已禁用 ---
type TaskCategory = 'active' | 'ended' | 'disabled'

function getTaskCategory(t: TaskItem): TaskCategory {
  if (!t.enabled) return 'disabled'
  if (t.subscription_completed === true) return 'ended'
  return 'active'
}

const CATEGORY_LABELS: Record<TaskCategory, string> = { active: '进行中', ended: '已完结', disabled: '已禁用' }

const taskAccountMap = computed(() => {
  const map = new Map<number, ResolvedTaskAccount>()
  for (const task of tasks.value || []) {
    map.set(task.id, resolveTaskAccount(task, driveAccounts.value))
  }
  return map
})

function getTaskAccount(task: TaskItem): ResolvedTaskAccount {
  return taskAccountMap.value.get(task.id) || resolveTaskAccount(task, driveAccounts.value)
}

const UNASSIGNED_ACCOUNT = '__NONE__'

const driveTypeOptions = computed(() => {
  const counts = new Map<string, number>()
  for (const task of tasks.value || []) {
    const { driveType } = getTaskAccount(task)
    if (!driveType) continue
    counts.set(driveType, (counts.get(driveType) || 0) + 1)
  }
  return Array.from(counts.entries())
    .sort((a, b) => getDriveTypeLabel(a[0]).localeCompare(getDriveTypeLabel(b[0]), 'zh-CN'))
    .map(([code, count]) => ({ code, count }))
})

const accountOptions = computed(() => {
  const counts = new Map<string, { count: number; driveType: string }>()
  let unassigned = 0
  let unassignedAuto = 0
  for (const task of tasks.value || []) {
    const resolved = getTaskAccount(task)
    if (selectedDriveType.value && resolved.driveType !== selectedDriveType.value) continue
    if (!resolved.accountName) {
      unassigned += 1
      if (!String(task.shareurl || '').trim() && !String(task.account_name || '').trim()) {
        unassignedAuto += 1
      }
      continue
    }
    const entry = counts.get(resolved.accountName) || { count: 0, driveType: resolved.driveType }
    entry.count += 1
    counts.set(resolved.accountName, entry)
  }
  const options = Array.from(counts.entries())
    .sort((a, b) => a[0].localeCompare(b[0], 'zh-CN'))
    .map(([name, meta]) => ({
      value: name,
      label: selectedDriveType.value || !meta.driveType ? name : `${name}（${getDriveTypeLabel(meta.driveType)}）`,
      count: meta.count,
    }))
  if (unassigned > 0) {
    const unassignedLabel =
      unassignedAuto === unassigned
        ? '自动选号'
        : unassignedAuto > 0
          ? '自动选号 / 待匹配'
          : '未识别账号'
    options.push({ value: UNASSIGNED_ACCOUNT, label: unassignedLabel, count: unassigned })
  }
  return options
})

const showDriveAccountFilters = computed(
  () =>
    driveTypeOptions.value.length > 1
    || accountOptions.value.length > 1
    || Boolean(selectedDriveType.value)
    || Boolean(selectedAccountName.value),
)

watch(accountOptions, (options) => {
  if (!selectedAccountName.value) return
  if (!options.some((opt) => opt.value === selectedAccountName.value)) {
    selectedAccountName.value = ''
  }
})

const hasActiveFilters = computed(() =>
  Boolean(searchQuery.value.trim() || selectedCategory.value || onlyBroken.value || selectedDriveType.value || selectedAccountName.value),
)

const filteredTasks = computed(() => {
  const list = tasks.value || []
  const q = searchQuery.value.trim().toLowerCase()
  const filtered = list.filter((t) => {
    if (selectedCategory.value && getTaskCategory(t) !== selectedCategory.value) return false
    if (onlyBroken.value && !String(t.shareurl_ban || '').trim()) return false
    const matchesKeyword = !q || t.taskname.toLowerCase().includes(q) || t.shareurl.toLowerCase().includes(q) || t.savepath.toLowerCase().includes(q)
    const resolved = getTaskAccount(t)
    const matchesDriveType = !selectedDriveType.value || resolved.driveType === selectedDriveType.value
    const matchesAccount = !selectedAccountName.value
      || (selectedAccountName.value === UNASSIGNED_ACCOUNT ? !resolved.accountName : resolved.accountName === selectedAccountName.value)
    return matchesKeyword && matchesDriveType && matchesAccount
  })
  return sortDramaTasks(filtered, sortMode.value, getTaskCategory)
})

const batchDeletePreview = computed(() => {
  const byId = new Map((tasks.value ?? []).map(task => [task.id, task]))
  const visibleIds = new Set(filteredTasks.value.map(task => task.id))
  return selectedTaskIds.value.map(id => ({
    id,
    task: byId.get(id),
    outsideFilter: !visibleIds.has(id),
  }))
})
const outsideFilterCount = computed(() => batchDeletePreview.value.filter(item => item.outsideFilter).length)

function clearFilters() {
  searchQuery.value = ''
  selectedCategory.value = ''
  onlyBroken.value = false
  selectedDriveType.value = ''
  selectedAccountName.value = ''
}

function toggleCategoryFilter(cat: TaskCategory) {
  selectedCategory.value = selectedCategory.value === cat ? '' : cat
}

const groupedTasks = computed(() => {
  const groups: { category: TaskCategory; label: string; tasks: TaskItem[] }[] = []
  for (const cat of ['active', 'ended', 'disabled'] as TaskCategory[]) {
    const items = filteredTasks.value.filter((t) => getTaskCategory(t) === cat)
    if (items.length) groups.push({ category: cat, label: CATEGORY_LABELS[cat], tasks: items })
  }
  return groups
})

const categoryCounts = computed(() => {
  const list = tasks.value || []
  return {
    active: list.filter((t) => getTaskCategory(t) === 'active').length,
    ended: list.filter((t) => getTaskCategory(t) === 'ended').length,
    disabled: list.filter((t) => getTaskCategory(t) === 'disabled').length,
  }
})

// --- Batch actions ---
function handleRunAll() {
  launcher.streamLogTitle.value = '执行全部：日志'
  launcher.streamLogUrl.value = '/api/tasks/run-all/stream'
  launcher.streamLogMethod.value = 'POST'
  launcher.streamLogBody.value = null
  launcher.showStreamLog.value = true
}

function handleRepairBanned() {
  repairMutation.mutate(undefined, {
    onSuccess: () => toast.success('修复失效完成'),
    onError: (e: any) => toast.error(e?.message || '修复失效失败'),
  })
}

function handleStopCompleted() {
  stopMutation.mutate(undefined, {
    onSuccess: (res) => {
      const deleted = Number(res?.deleted || 0)
      const stopped = Number(res?.stopped || 0)
      if (deleted > 0) {
        toast.success(`已处理完结任务：停止 ${stopped} 个，自动删除 ${deleted} 个`)
      } else {
        toast.success(`停止完结任务完成（已停止 ${stopped} 个）`)
      }
    },
    onError: (e: any) => toast.error(e?.message || '停止完结任务失败'),
  })
}

function handleSyncSnapshots() {
  syncMutation.mutate(undefined, {
    onSuccess: () => {
      void loadDramaProgress()
      toast.success('已存进度刷新完成')
    },
    onError: (e: any) => toast.error(e?.message || '刷新进度失败'),
  })
}

// --- Scheduler ---
function handleSaveScheduler(payload: { enabled: boolean; crontab: string; timezone: string }) {
  schedulerMutation.mutate(payload, {
    onSuccess: () => {
      toast.success('调度配置已保存')
      schedulerModalOpen.value = false
    },
    onError: (e: any) => toast.error(e?.message || '保存调度配置失败'),
  })
}

// --- Per-task actions ---
function buildRunOncePayloadFromTask(task: TaskItem) {
  const shareurls = (task.shareurls || [])
    .map((x) => String(x.url || '').trim())
    .filter(Boolean)
  return {
    task_uid: String(task.task_uid || '').trim(),
    task_type: task.task_type,
    taskname: String(task.taskname || '').trim(),
    shareurl: String(task.shareurl || '').trim(),
    shareurls,
    savepath: String(task.savepath || '').trim(),
    sync_task_uids: [...(task.sync_task_uids || [])],
    pattern: task.pattern ?? null,
    replace: task.replace ?? null,
    enddate: task.enddate ?? null,
    ignore_extension: Boolean(task.ignore_extension),
    sort_index: task.sort_index ?? null,
    startfid: task.startfid ?? null,
    account_name: task.account_name ?? null,
    update_subdir: task.update_subdir ?? null,
    tmdb_id: task.tmdb_id ?? null,
    tmdb_media_type: task.tmdb_media_type ?? null,
    enabled: Boolean(task.enabled),
    addition: { ...(task.addition || {}) },
    extra: {
      ...(task.extra || {}),
      allow_once: true,
      runweek: [],
    },
  }
}

function handleRunOnceTask(task: TaskItem) {
  launcher.streamLogTitle.value = `运行一次: ${task.taskname}`
  launcher.streamLogUrl.value = '/api/tasks/run/stream'
  launcher.streamLogMethod.value = 'POST'
  launcher.streamLogBody.value = buildRunOncePayloadFromTask(task)
  launcher.showStreamLog.value = true
}

function handleEdit(task: TaskItem) {
  launcher.openEdit(task)
}

function handleDeleteConfirm(task: TaskItem) {
  taskToDelete.value = task
  deleteDialogOpen.value = true
}

function handleDeleteExecute() {
  if (!taskToDelete.value) return
  deleteMutation.mutate(taskToDelete.value.id, {
    onSuccess: () => {
      toast.success('任务已删除')
      deleteDialogOpen.value = false
      taskToDelete.value = null
    },
    onError: (e: any) => toast.error(e?.message || '删除失败'),
  })
}

function handleToggleStatus(task: TaskItem) {
  statusMutation.mutate(
    { taskId: task.id, enabled: !task.enabled },
    {
      onSuccess: () => toast.success(task.enabled ? '已暂停' : '已启用'),
      onError: (e: any) => toast.error(e?.message || '操作失败'),
    },
  )
}

async function handleCloneTask(task: TaskItem) {
  try {
    const cloned = await cloneTask(task.id)
    toast.success(`已克隆任务「${cloned.taskname}」（默认已暂停）`)
    queryClient.invalidateQueries({ queryKey: ['tasks'] })
  } catch (e: any) {
    toast.error(e?.message || '克隆任务失败')
  }
}
</script>

<template>
  <div class="min-h-full">
    <!-- Header -->
    <PageHeader
      title="追剧任务"
      subtitle="管理网盘分享追剧转存、全局调度策略与 115 离线下载"
      :icon="Film"
    >
      <template #actions>
        <Button v-if="canWriteTask" size="sm" @click="launcher.openCreate()">
          <Plus class="mr-1.5 h-4 w-4" />
          新建追剧任务
        </Button>
      </template>
    </PageHeader>

    <!-- Content: 单页全宽平铺（无双项左侧栏） -->
    <div class="px-4 py-6 sm:px-6">
      <div class="mx-auto max-w-[1680px]">
        <PageFrame>
          <div class="space-y-4">
            <!-- 1. 顶部单行紧凑状态 + 调度策略条 -->
            <div class="glass-panel flex flex-wrap items-center justify-between gap-3 px-4 py-2.5 text-xs">
              <div class="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  class="status-chip"
                  :class="{ 'status-chip--active': selectedCategory === 'active' }"
                  title="点击仅看进行中任务"
                  @click="toggleCategoryFilter('active')"
                >
                  <span class="stat-tile__dot stat-tile__dot--active" />
                  <span>进行中</span>
                  <strong class="tabular-nums">{{ categoryCounts.active }}</strong>
                </button>
                <button
                  type="button"
                  class="status-chip"
                  :class="{ 'status-chip--active': selectedCategory === 'ended' }"
                  title="点击仅看已完结任务"
                  @click="toggleCategoryFilter('ended')"
                >
                  <span class="stat-tile__dot stat-tile__dot--ended" />
                  <span>已完结</span>
                  <strong class="tabular-nums">{{ categoryCounts.ended }}</strong>
                </button>
                <button
                  type="button"
                  class="status-chip"
                  :class="{ 'status-chip--active': selectedCategory === 'disabled' }"
                  title="点击仅看已禁用任务"
                  @click="toggleCategoryFilter('disabled')"
                >
                  <span class="stat-tile__dot stat-tile__dot--disabled" />
                  <span>已禁用</span>
                  <strong class="tabular-nums">{{ categoryCounts.disabled }}</strong>
                </button>

                <span class="hidden h-4 w-px bg-[hsl(var(--border))] sm:inline-block" />

                <span
                  v-if="schedulerData"
                  class="inline-flex items-center gap-1.5 rounded-full border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.35)] px-2.5 py-1 text-[11px] text-[hsl(var(--muted-foreground))]"
                >
                  <span
                    class="h-1.5 w-1.5 rounded-full"
                    :class="schedulerForm.enabled ? 'bg-emerald-500' : 'bg-slate-400'"
                  />
                  <span>{{ schedulerForm.enabled ? '定时调度' : '调度未启用' }}</span>
                  <code v-if="schedulerForm.crontab" class="font-mono text-[hsl(var(--foreground))]">
                    {{ schedulerForm.crontab }}
                  </code>
                </span>
                <span
                  v-if="skipTransferred"
                  class="hidden rounded-full bg-emerald-500/12 px-2 py-0.5 text-[11px] font-medium text-emerald-700 dark:text-emerald-300 sm:inline-flex"
                >
                  跳过已转存历史
                </span>
              </div>

              <div class="flex flex-wrap items-center gap-2">
                <Button
                  size="sm"
                  variant="outline"
                  class="h-8 rounded-full text-xs"
                  @click="schedulerModalOpen = true"
                >
                  <SlidersHorizontal class="mr-1.5 h-3.5 w-3.5" />
                  调度与策略
                </Button>
              </div>
            </div>

            <!-- 2. 顶部可折叠：115 离线下载（非 115 用户首屏自动隐藏且免请求；含 115/受限子账号/?tab=offline/存量任务自动展示） -->
            <div v-if="showOfflinePanel" ref="offlineSectionEl" id="offline-downloads" class="glass-panel overflow-hidden">
              <div
                class="flex flex-wrap items-center justify-between gap-2 px-4 py-3 cursor-pointer select-none transition hover:bg-[hsl(var(--muted)/0.25)]"
                @click="offlineExpanded = !offlineExpanded"
              >
                <div class="flex min-w-0 items-center gap-2.5">
                  <span class="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-amber-500/12 text-amber-600 dark:text-amber-400">
                    <Magnet class="h-4 w-4" />
                  </span>
                  <div class="min-w-0">
                    <div class="flex flex-wrap items-center gap-2">
                      <span class="text-sm font-semibold text-[hsl(var(--foreground))]">115 离线下载</span>
                      <span
                        v-if="offlineSummary.active > 0"
                        class="rounded-full bg-sky-500/15 px-2 py-0.5 text-[10.5px] font-semibold text-sky-700 dark:text-sky-300"
                      >
                        进行中 {{ offlineSummary.active }}
                      </span>
                      <span
                        v-else-if="offlineSummary.total > 0"
                        class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10.5px] text-[hsl(var(--muted-foreground))]"
                      >
                        共 {{ offlineSummary.total }} 项
                      </span>
                      <span v-else class="text-[11px] text-[hsl(var(--muted-foreground))]">
                        支持 magnet / ed2k / HTTP(S) 直链，完成后自动广告清洗并唤醒整理
                      </span>
                    </div>
                  </div>
                </div>

                <div class="flex flex-wrap items-center gap-2" @click.stop>
                  <Button
                    size="sm"
                    variant="outline"
                    class="h-7 rounded-full px-2.5 text-xs"
                    @click="adFilterModalOpen = true"
                  >
                    <Filter class="mr-1 h-3 w-3 text-amber-500" />
                    广告过滤规则
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    class="h-7 rounded-full px-2.5 text-xs text-[hsl(var(--muted-foreground))]"
                    @click="router.push('/subscriptions?source=magnet')"
                  >
                    磁力自动订阅
                    <ArrowUpRight class="ml-0.5 h-3 w-3" />
                  </Button>
                  <button
                    type="button"
                    class="flex h-7 w-7 items-center justify-center rounded-full text-[hsl(var(--muted-foreground))] transition hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                    :aria-expanded="offlineExpanded"
                    :title="offlineExpanded ? '收起 115 离线下载' : '展开 115 离线下载'"
                    @click="offlineExpanded = !offlineExpanded"
                  >
                    <ChevronDown class="h-4 w-4 transition-transform duration-200" :class="offlineExpanded ? 'rotate-180' : ''" />
                  </button>
                </div>
              </div>

              <div v-if="offlineExpanded" class="border-t border-[hsl(var(--border)/0.65)] p-4">
                <OfflineTasksSection @updated="handleOfflineUpdated" />
              </div>
            </div>

            <!-- 2. 工具栏：搜索 + 批量运维 + 排序/视图（单入口新建，不重复按钮） -->
            <div class="glass-panel flex flex-wrap items-center gap-2 px-4 py-3">
              <div class="relative min-w-[11rem] flex-1 sm:max-w-xs">
                <Search class="pointer-events-none absolute left-3.5 top-1/2 h-4 w-4 -translate-y-1/2 text-[hsl(var(--muted-foreground))]" />
                <Input
                  v-model="searchQuery"
                  placeholder="搜索任务名称 / 链接 / 目录..."
                  class="h-9 rounded-full border-[hsl(var(--border))] bg-[hsl(var(--background))] pl-10"
                />
              </div>
              <span class="hidden h-5 w-px bg-[hsl(var(--border))] sm:block" />
              <Button v-if="canRunTask" size="sm" variant="outline" class="rounded-full" :disabled="runAllMutation.isPending.value" @click="handleRunAll">
                <Play class="mr-1 h-3.5 w-3.5" /> 执行全部
              </Button>
              <Button v-if="canWriteTask" size="sm" variant="outline" class="rounded-full" :disabled="repairMutation.isPending.value" @click="handleRepairBanned">
                <Wrench class="mr-1 h-3.5 w-3.5" /> 修复失效
              </Button>
              <Button
                size="sm"
                :variant="onlyBroken ? 'default' : 'outline'"
                class="rounded-full"
                data-testid="tasks-only-broken-toggle"
                @click="onlyBroken = !onlyBroken"
              >
                仅失效链接
              </Button>
              <Button v-if="canWriteTask" size="sm" variant="outline" class="rounded-full" :disabled="stopMutation.isPending.value" @click="handleStopCompleted">
                <Square class="mr-1 h-3.5 w-3.5" /> 停止完结
              </Button>
              <Button
                v-if="canWriteTask"
                size="sm"
                variant="outline"
                class="rounded-full"
                title="重扫全部追剧保存目录更新卡片已存集数；平时各任务运行时会自动更新扫描结果"
                :disabled="syncMutation.isPending.value"
                @click="handleSyncSnapshots"
              >
                <Camera class="mr-1 h-3.5 w-3.5" /> 刷新进度
              </Button>
              <div class="ml-auto flex flex-wrap items-center gap-2">
                <select
                  :value="sortMode"
                  class="h-8 rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 text-xs text-[hsl(var(--foreground))]"
                  title="切换追剧任务排序方式（自动记忆）"
                  @change="setSortMode(($event.target as HTMLSelectElement).value as TaskSortMode)"
                >
                  <option value="created">固定 ID（新建在前）</option>
                  <option value="id_asc">固定 ID（先建在前）</option>
                  <option value="recent">最近执行优先</option>
                  <option value="broken_first">失效链接置顶</option>
                  <option value="name">名称 A-Z</option>
                </select>
                <Button
                  v-if="canWriteTask"
                  size="sm"
                  :variant="batchMode ? 'default' : 'outline'"
                  class="rounded-full"
                  @click="toggleBatchMode"
                >
                  <CheckSquare class="mr-1 h-3.5 w-3.5" />
                  {{ batchMode ? '退出批量' : '批量管理' }}
                </Button>
                <Button v-if="hasActiveFilters" size="sm" variant="ghost" class="rounded-full" @click="clearFilters">
                  清空筛选
                </Button>
                <div
                  class="inline-flex items-center rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--background))] p-0.5 text-xs"
                  role="group"
                  aria-label="切换任务视图"
                >
                  <button
                    type="button"
                    class="inline-flex items-center gap-1 rounded-full px-2.5 py-1 font-medium transition cursor-pointer"
                    :class="viewMode === 'card' ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
                    title="卡片视图"
                    @click="setViewMode('card')"
                  >
                    <LayoutGrid class="h-3.5 w-3.5" />
                    <span class="hidden sm:inline">卡片</span>
                  </button>
                  <button
                    type="button"
                    class="inline-flex items-center gap-1 rounded-full px-2.5 py-1 font-medium transition cursor-pointer"
                    :class="viewMode === 'list' ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
                    title="紧凑列表视图（适合任务较多时快速浏览）"
                    @click="setViewMode('list')"
                  >
                    <List class="h-3.5 w-3.5" />
                    <span class="hidden sm:inline">列表</span>
                  </button>
                </div>
                <Button
                  variant="outline"
                  size="sm"
                  class="rounded-full"
                  @click="showProgressBoard = !showProgressBoard; if (showProgressBoard) loadDramaProgress()"
                >
                  <CalendarCheck class="mr-1 h-4 w-4" />
                  {{ showProgressBoard ? '隐藏进度' : '追剧进度' }}
                </Button>
              </div>
            </div>

            <!-- 追剧进度总览（按需展开） -->
            <div v-if="showProgressBoard && dramaProgress" class="glass-panel p-4 space-y-3">
              <div class="flex flex-wrap items-center justify-between gap-2 text-xs">
                <div class="font-semibold text-[hsl(var(--foreground))]">追剧进度总览</div>
                <div class="flex flex-wrap gap-3 text-[hsl(var(--muted-foreground))]">
                  <span>总任务 {{ dramaProgress.summary.total }}</span>
                  <span class="text-emerald-500">追更中 {{ dramaProgress.summary.active }}</span>
                  <span class="text-[hsl(var(--primary))]">已完结 {{ dramaProgress.summary.ended }}</span>
                  <span v-if="(dramaProgress.summary.quality_waiting_episodes ?? 0) > 0" class="text-amber-600 dark:text-amber-400">
                    等待高画质 {{ dramaProgress.summary.quality_waiting_episodes }} 集（{{ dramaProgress.summary.quality_waiting_tasks ?? 0 }} 任务）
                  </span>
                  <span v-if="(dramaProgress.summary.quality_upgraded_episodes ?? 0) > 0" class="text-teal-600 dark:text-teal-400">
                    已洗版 {{ dramaProgress.summary.quality_upgraded_episodes }} 集
                  </span>
                  <span>累计入库 {{ dramaProgress.summary.total_saved_files }} 个文件</span>
                </div>
              </div>
              <div class="grid gap-2.5 sm:grid-cols-2 lg:grid-cols-3">
                <div
                  v-for="item in dramaProgress.items.filter((x) => x.is_series !== false)"
                  :key="item.id"
                  class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--card)/0.65)] p-3 space-y-1.5 text-xs"
                >
                  <div class="flex items-center justify-between gap-2">
                    <span class="truncate font-medium text-[hsl(var(--foreground))]">{{ item.name }}</span>
                    <span
                      class="shrink-0 rounded-full px-2 py-0.5 text-[10px]"
                      :class="!item.enabled ? 'bg-slate-500/15 text-slate-400' : item.is_ended ? 'bg-emerald-500/15 text-emerald-500' : 'bg-[hsl(var(--primary)/0.15)] text-[hsl(var(--primary))]'"
                    >
                      {{ !item.enabled ? '已禁用' : item.is_ended ? (item.media_type === 'movie' ? '已入库' : '已完结') : '追更中' }}
                    </span>
                  </div>
                  <DramaProgressSummaryItem :item="item" />
                  <div
                    v-if="item.variant_counts && Object.keys(item.variant_counts).length > 0"
                    class="flex flex-wrap gap-1 pt-0.5"
                  >
                    <span
                      v-for="(cnt, ver) in item.variant_counts"
                      :key="ver"
                      class="rounded-md bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]"
                    >
                      {{ ver }} {{ cnt }}
                    </span>
                  </div>
                </div>
              </div>
              <div
                v-if="dramaProgress.items.some((x) => x.is_series === false)"
                class="border-t border-[hsl(var(--border)/0.6)] pt-2.5 space-y-2"
              >
                <div class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">电影任务</div>
                <div class="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
                  <div
                    v-for="item in dramaProgress.items.filter((x) => x.is_series === false)"
                    :key="item.id"
                    class="flex items-center justify-between gap-2 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--card)/0.55)] px-3 py-2 text-xs"
                  >
                    <span class="truncate font-medium text-[hsl(var(--foreground))]">{{ item.name }}</span>
                    <div class="flex shrink-0 items-center gap-2">
                      <span class="text-[11px] text-[hsl(var(--muted-foreground))]">
                        单片 · {{ item.saved_files_count ?? 0 }} 个文件
                      </span>
                      <span
                        class="rounded-full px-2 py-0.5 text-[10px]"
                        :class="!item.enabled ? 'bg-slate-500/15 text-slate-400' : item.is_ended ? 'bg-emerald-500/15 text-emerald-500' : 'bg-[hsl(var(--primary)/0.15)] text-[hsl(var(--primary))]'"
                      >
                        {{ !item.enabled ? '已禁用' : item.is_ended ? '已入库' : '追更中' }}
                      </span>
                    </div>
                  </div>
                </div>
              </div>
            </div>

            <!-- 3. 网盘 / 账号筛选（仅多盘或多账号时浮现，单盘单账号自动隐藏节省首屏空间） -->
            <div v-if="showDriveAccountFilters" class="glass-panel px-4 py-2.5">
              <div v-if="driveTypeOptions.length > 1 || selectedDriveType" class="flex flex-wrap items-center gap-1.5">
                <span class="mr-1.5 flex w-12 flex-shrink-0 items-center gap-1 text-xs font-medium text-[hsl(var(--muted-foreground))]">
                  <HardDrive class="h-3.5 w-3.5" />
                  网盘
                </span>
                <button
                  type="button"
                  class="filter-pill"
                  :class="{ 'filter-pill--active': !selectedDriveType }"
                  @click="selectedDriveType = ''"
                >
                  全部
                </button>
                <button
                  v-for="option in driveTypeOptions"
                  :key="option.code"
                  type="button"
                  class="filter-pill"
                  :class="{ 'filter-pill--active': selectedDriveType === option.code }"
                  @click="selectedDriveType = selectedDriveType === option.code ? '' : option.code"
                >
                  {{ getDriveTypeLabel(option.code) }}
                  <span class="filter-pill__count">{{ option.count }}</span>
                </button>
              </div>

              <div
                v-if="(driveTypeOptions.length > 1 || selectedDriveType) && (accountOptions.length > 1 || selectedAccountName)"
                class="hairline my-2"
              />

              <div v-if="accountOptions.length > 1 || selectedAccountName" class="flex flex-wrap items-center gap-1.5">
                <span class="mr-1.5 flex w-12 flex-shrink-0 items-center gap-1 text-xs font-medium text-[hsl(var(--muted-foreground))]">
                  <User class="h-3.5 w-3.5" />
                  账号
                </span>
                <select
                  v-if="accountOptions.length > 8"
                  v-model="selectedAccountName"
                  class="h-8 min-w-[180px] rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-3 text-xs text-[hsl(var(--foreground))]"
                  title="按网盘账号筛选追剧任务"
                >
                  <option value="">全部账号（{{ accountOptions.length }} 个）</option>
                  <option v-for="account in accountOptions" :key="account.value" :value="account.value">
                    {{ account.label }}（{{ account.count }}）
                  </option>
                </select>
                <template v-else>
                  <button
                    type="button"
                    class="filter-pill"
                    :class="{ 'filter-pill--active': !selectedAccountName }"
                    @click="selectedAccountName = ''"
                  >
                    全部
                  </button>
                  <button
                    v-for="account in accountOptions"
                    :key="account.value"
                    type="button"
                    class="filter-pill"
                    :class="{ 'filter-pill--active': selectedAccountName === account.value }"
                    @click="selectedAccountName = selectedAccountName === account.value ? '' : account.value"
                  >
                    {{ account.label }}
                    <span class="filter-pill__count">{{ account.count }}</span>
                  </button>
                </template>
              </div>
            </div>

            <!-- 4. 追剧转存任务主区 -->
            <div v-if="isLoading" class="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
              <Skeleton v-for="i in 6" :key="i" class="h-52 rounded-[1.15rem]" />
            </div>

            <div
              v-else-if="filteredTasks.length === 0 && hasActiveFilters"
              class="glass-panel flex flex-col items-center justify-center gap-3 px-6 py-14"
            >
              <p class="text-sm text-[hsl(var(--muted-foreground))]">当前筛选条件下没有匹配的任务</p>
              <Button size="sm" variant="outline" class="rounded-full" @click="clearFilters">清空筛选</Button>
            </div>

            <div
              v-else-if="filteredTasks.length === 0"
              class="glass-panel flex flex-col items-center justify-center px-6 py-14"
            >
              <div class="mb-3 flex h-14 w-14 items-center justify-center rounded-full bg-[hsl(var(--muted))]/70">
                <Film class="h-7 w-7 text-[hsl(var(--muted-foreground))]" />
              </div>
              <h3 class="mb-1 text-base font-semibold tracking-tight text-[hsl(var(--foreground))]">还没有追剧任务</h3>
              <p v-if="canWriteTask" class="mb-4 text-xs text-[hsl(var(--muted-foreground))]">用分享链接创建追剧任务，定时自动转存新剧集。</p>
              <Button v-if="canWriteTask" size="sm" class="rounded-full" @click="launcher.openCreate()">
                <Plus class="mr-1 h-4 w-4" />
                新建追剧任务
              </Button>
            </div>

            <div v-else class="space-y-6">
              <div v-for="group in groupedTasks" :key="group.category">
                <div class="group-head">
                  <span class="stat-tile__dot" :class="`stat-tile__dot--${group.category}`" />
                  <h2 class="group-head__label">{{ group.label }}</h2>
                  <span class="filter-pill__count">{{ group.tasks.length }}</span>
                </div>
                <div v-if="viewMode === 'card'" class="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
                  <TaskCard
                    v-for="task in group.tasks"
                    :key="task.id"
                    :task="task"
                    :account="getTaskAccount(task)"
                    :progress-info="dramaProgressById.get(task.id)"
                    :batch-mode="batchMode"
                    :selected="selectedTaskSet.has(task.id)"
                    @toggle-select="handleToggleSelectTask"
                    @replace-link="handleOpenReplaceLink"
                    @view-logs="handleOpenExecLogs"
                    @check-records="cutoverTarget = $event"
                    @run-once="handleRunOnceTask"
                    @edit="handleEdit"
                    @clone="handleCloneTask"
                    @delete="handleDeleteConfirm"
                    @toggle-status="handleToggleStatus"
                    @quality-flushed="handleQualityFlushed"
                  />
                </div>
                <div v-else class="glass-panel overflow-hidden">
                  <div class="hidden md:grid md:grid-cols-[minmax(190px,1.5fr)_minmax(160px,1.2fr)_minmax(150px,1fr)_minmax(125px,0.85fr)_auto] items-center gap-3 border-b border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] px-4 py-2 text-[11px] font-medium text-[hsl(var(--muted-foreground))]">
                    <span>任务名称 / 状态</span>
                    <span>账号 / 保存目录</span>
                    <span>更新进度</span>
                    <span>最近执行</span>
                    <span class="text-right">操作</span>
                  </div>
                  <div class="divide-y divide-[hsl(var(--border)/0.65)]">
                    <TaskListRow
                      v-for="task in group.tasks"
                      :key="task.id"
                      :task="task"
                      :account="getTaskAccount(task)"
                      :progress-info="dramaProgressById.get(task.id)"
                      :batch-mode="batchMode"
                      :selected="selectedTaskSet.has(task.id)"
                      @toggle-select="handleToggleSelectTask"
                      @replace-link="handleOpenReplaceLink"
                      @view-logs="handleOpenExecLogs"
                      @check-records="cutoverTarget = $event"
                      @run-once="handleRunOnceTask"
                      @edit="handleEdit"
                      @clone="handleCloneTask"
                      @delete="handleDeleteConfirm"
                      @toggle-status="handleToggleStatus"
                      @quality-flushed="handleQualityFlushed"
                    />
                  </div>
                </div>
              </div>
            </div>
          </div>
        </PageFrame>
      </div>
    </div>

    <DramaTaskLauncher :launcher="launcher" />

    <!-- 全局调度与转存策略居中弹窗 -->
    <DramaSchedulerModal
      :open="schedulerModalOpen"
      :can-write="canWriteTask"
      :enabled="schedulerForm.enabled"
      :crontab="schedulerForm.crontab"
      :timezone="schedulerForm.timezone"
      :skip-transferred="skipTransferred"
      :saving-scheduler="schedulerMutation.isPending.value"
      :saving-skip-transferred="savingSkipTransferred"
      @close="schedulerModalOpen = false"
      @save-scheduler="handleSaveScheduler"
      @toggle-skip-transferred="handleToggleSkipTransferred"
    />

    <!-- 115 离线广告过滤居中弹窗 -->
    <OfflineAdFilterModal
      :open="adFilterModalOpen"
      :can-write="canWriteTask"
      @close="adFilterModalOpen = false"
    />

    <!-- 批量管理悬浮操作条（Shift 连选 / 按状态快选 / 批量启停删） -->
    <div
      v-if="batchMode"
      class="fixed bottom-[calc(84px+env(safe-area-inset-bottom,0px))] left-1/2 z-40 flex max-w-[calc(100vw-1.5rem)] -translate-x-1/2 flex-wrap items-center justify-center gap-2 rounded-2xl border border-[hsl(var(--primary)/0.45)] bg-[hsl(var(--card)/0.96)] px-4 py-2.5 shadow-xl backdrop-blur-md text-xs md:bottom-6 md:rounded-full"
    >
      <span class="font-semibold text-[hsl(var(--foreground))]">已选 {{ selectedTaskIds.length }} 项</span>
      <button type="button" class="rounded-full border border-[hsl(var(--border))] px-2.5 py-1 hover:bg-[hsl(var(--accent))] cursor-pointer" @click="selectAllFilteredTasks">全选当前</button>
      <button type="button" class="rounded-full border border-[hsl(var(--border))] px-2.5 py-1 hover:bg-[hsl(var(--accent))] cursor-pointer" @click="selectTasksByPreset('ended')">选已完结</button>
      <button type="button" class="rounded-full border border-[hsl(var(--border))] px-2.5 py-1 hover:bg-[hsl(var(--accent))] cursor-pointer" @click="selectTasksByPreset('disabled')">选已禁用</button>
      <button type="button" class="rounded-full border border-rose-500/35 px-2.5 py-1 text-rose-500 hover:bg-rose-500/10 cursor-pointer" @click="selectTasksByPreset('broken')">选链接失效</button>
      <span class="hidden h-4 w-px bg-[hsl(var(--border))] sm:inline-block" />
      <Button size="sm" variant="outline" class="h-7 rounded-full text-xs" :disabled="!selectedTaskIds.length || batchBusy" @click="executeBatchTasks('enable')">
        <Power class="mr-1 h-3 w-3 text-emerald-500" />
        批量启用
      </Button>
      <Button size="sm" variant="outline" class="h-7 rounded-full text-xs" :disabled="!selectedTaskIds.length || batchBusy" @click="executeBatchTasks('pause')">
        <Square class="mr-1 h-3 w-3" />
        批量暂停
      </Button>
      <Button size="sm" variant="destructive" class="h-7 rounded-full text-xs" :disabled="!selectedTaskIds.length || batchBusy" @click="batchDeleteDialogOpen = true">
        <Trash2 class="mr-1 h-3 w-3" />
        批量删除 ({{ selectedTaskIds.length }})
      </Button>
      <button type="button" class="rounded-full p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] cursor-pointer" title="退出批量模式 (Esc)" @click="toggleBatchMode">
        <X class="h-3.5 w-3.5" />
      </button>
    </div>

    <SlotCutoverDialog v-if="cutoverTarget" open :task="cutoverTarget" @close="cutoverTarget = null" />
    <TaskExecutionLogDialog
      v-model:open="execLogDialogOpen"
      :task="execLogTarget"
    />

    <ResourceSearchDialog
      v-model:visible="replaceLinkDialogOpen"
      :initial-query="replaceLinkTarget?.taskname || ''"
      @select="handleSelectReplacementLink"
    />

    <!-- Batch Delete Confirm Dialog -->
    <AlertDialog :open="batchDeleteDialogOpen" @update:open="batchDeleteDialogOpen = $event">
      <AlertDialogContent class="rounded-[1.15rem] border-[hsl(var(--border))] bg-[hsl(var(--background))] sm:rounded-[1.15rem]">
        <AlertDialogHeader>
          <AlertDialogTitle>确认批量删除 {{ selectedTaskIds.length }} 个追剧任务</AlertDialogTitle>
          <AlertDialogDescription>
            将删除选中的 {{ selectedTaskIds.length }} 个追剧任务，已转存到网盘的文件会保留。如需同时删除文件，请前往「整理记录」。
            <span v-if="outsideFilterCount" class="mt-1 block font-medium text-amber-700 dark:text-amber-300">
              其中 {{ outsideFilterCount }} 项不在当前筛选结果中，也会一并删除。
            </span>
          </AlertDialogDescription>
        </AlertDialogHeader>
        <div class="max-h-40 overflow-y-auto rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] p-2.5 text-xs space-y-1">
          <div v-for="{ id, task, outsideFilter } in batchDeletePreview" :key="id" class="flex items-center justify-between gap-2">
            <span class="min-w-0 break-all font-medium text-[hsl(var(--foreground))]">{{ task?.taskname || `任务 #${id}` }}</span>
            <span v-if="outsideFilter" class="shrink-0 rounded-full bg-amber-500/10 px-2 py-0.5 text-amber-700 dark:text-amber-300">
              {{ task ? '当前筛选外' : '当前列表外' }}
            </span>
            <span v-if="task" class="max-w-[40%] truncate text-[11px] text-[hsl(var(--muted-foreground))]" :title="task.savepath">{{ task.savepath || '-' }}</span>
          </div>
        </div>
        <AlertDialogFooter>
          <AlertDialogCancel class="rounded-full" @click="batchDeleteDialogOpen = false">取消</AlertDialogCancel>
          <AlertDialogAction class="rounded-full bg-red-600 hover:bg-red-700" :disabled="batchBusy" @click="executeBatchTasks('delete')">
            {{ batchBusy ? '删除中...' : `确认删除 (${selectedTaskIds.length})` }}
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>

    <!-- Delete Confirm Dialog -->
    <AlertDialog :open="deleteDialogOpen" @update:open="deleteDialogOpen = $event">
      <AlertDialogContent
        class="rounded-[1.15rem] border-[hsl(var(--border))] bg-[hsl(var(--background))] sm:rounded-[1.15rem]"
      >
        <AlertDialogHeader>
          <AlertDialogTitle>确认删除</AlertDialogTitle>
          <AlertDialogDescription>
            确定要删除任务「{{ taskToDelete?.taskname }}」吗？此操作不可撤销。
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel class="rounded-full" @click="deleteDialogOpen = false">取消</AlertDialogCancel>
          <AlertDialogAction class="rounded-full bg-red-600 hover:bg-red-700" @click="handleDeleteExecute">
            删除
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  </div>
</template>

<style scoped>
.status-chip {
  display: inline-flex;
  align-items: center;
  gap: 0.4rem;
  border-radius: 9999px;
  border: 1px solid hsl(var(--border) / 0.7);
  background: hsl(var(--background) / 0.7);
  padding: 0.28rem 0.65rem;
  font-size: 0.75rem;
  color: hsl(var(--muted-foreground));
  cursor: pointer;
  transition: all 0.16s ease;
}

.status-chip:hover {
  border-color: hsl(var(--primary) / 0.5);
  color: hsl(var(--foreground));
}

.status-chip strong {
  color: hsl(var(--foreground));
  font-weight: 600;
}

.status-chip--active {
  border-color: hsl(var(--primary));
  background: hsl(var(--primary) / 0.12);
  color: hsl(var(--foreground));
}

.stat-tile__dot {
  height: 0.48rem;
  width: 0.48rem;
  flex-shrink: 0;
  border-radius: 9999px;
  background: hsl(var(--muted-foreground));
}

.stat-tile__dot--active {
  background: linear-gradient(135deg, hsl(145 70% 52%), hsl(160 70% 42%));
  box-shadow: 0 0 0 3px hsl(145 70% 52% / 0.16);
}

.stat-tile__dot--ended {
  background: linear-gradient(135deg, hsl(190 70% 52%), hsl(210 80% 55%));
  box-shadow: 0 0 0 3px hsl(200 75% 52% / 0.16);
}

.stat-tile__dot--disabled {
  background: linear-gradient(135deg, hsl(215 16% 62%), hsl(215 16% 48%));
  box-shadow: 0 0 0 3px hsl(215 16% 55% / 0.16);
}

.group-head {
  display: flex;
  align-items: center;
  gap: 0.45rem;
  margin-bottom: 0.75rem;
  padding-left: 0.15rem;
}

.group-head__label {
  font-size: 0.8rem;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: hsl(var(--foreground));
}
</style>
