<script setup lang="ts">
import { ref, reactive, computed, watch, nextTick, onBeforeUnmount } from 'vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import {
  X, Eye, Loader2, ChevronDown, ChevronUp, Folder, FolderOpen, Search,
  Play, ArrowUp, ArrowDown, FileText, ChevronRight, GripVertical, BookOpen, Check, Sparkles,
} from 'lucide-vue-next'
import { previewShare, previewShareBatch, browseDrive } from '@/api/tasks'
import { fetchCategoryRules, fetchMonitorSources, fetchOrganizeTasks } from '@/api/monitorOrganize'
import type { CategoryRules, MonitorSourceItem, OrganizeTaskItem } from '@/types/monitorOrganize'
import type { TaskSuggestionItem } from '@/types/resourceSearch'
import ResourceSearchDialog, { type ResourceSearchAction } from '@/components/business/drama/ResourceSearchDialog.vue'
import SharePreviewDialog, { type SharePreviewTransferSelectedPayload } from '@/components/business/drama/SharePreviewDialog.vue'
import { searchTMDB, fetchTMDBDetail } from '@/api/media'
import { useToast } from '@/composables/useToast'
import { useCreateTaskMutation, useUpdateTaskMutation, useCheckTaskShareUrlsMutation, useActivateTaskShareUrlMutation } from '@/hooks/mutations/tasks'
import { useDriveAccountsQuery, usePluginsQuery } from '@/hooks/queries/extensions'
import { useSyncTasksQuery } from '@/hooks/queries/sync'
import { useMagicRegexQuery } from '@/hooks/queries/tasks'
import { detectDriveTypeByUrl } from '@/utils/driveType'
import { buildSubdirShareurl } from '@/utils/shareUrl'
import { parseServerDate } from '@/lib/datetime'
import { extractErrorMessage } from '@/lib/driveAuth'
import type { DramaTaskPreset } from '@/types/dramaLauncher'
import type { TaskItem, SharePreviewItem, DriveBrowseItem, TaskShareUrlItem } from '@/types/tasks'
import type { TMDBBrief } from '@/types/media'

const props = defineProps<{
  open: boolean
  editTask?: TaskItem
  presetTmdb?: DramaTaskPreset | null
}>()

const emit = defineEmits<{
  close: []
  'run-once': [payload: Record<string, any>]
}>()

const { toast } = useToast()
const createMutation = useCreateTaskMutation()
const updateMutation = useUpdateTaskMutation()
const checkShareUrlsMutation = useCheckTaskShareUrlsMutation()
const activateShareUrlMutation = useActivateTaskShareUrlMutation()
const { data: accountsData } = useDriveAccountsQuery()
const { data: syncTasksData } = useSyncTasksQuery()
const { data: pluginsData } = usePluginsQuery()
const { data: magicRegexData } = useMagicRegexQuery()

const plugins = computed(() =>
  (pluginsData.value || []).filter((p) => p.enabled && p.task_config_fields && p.task_config_fields.length > 0),
)

const activeAccounts = computed(() =>
  (accountsData.value || []).filter((a) => a.enabled && a.runtime_status === 'active'),
)
const syncTasks = computed(() => syncTasksData.value || [])

const isEditing = computed(() => Boolean(props.editTask?.id))
const title = computed(() => (isEditing.value ? '编辑追剧任务' : '新建追剧任务'))

// Form state
const state = reactive({
  taskname: '',
  shareurl: '',
  savepath: '',
  account_choice: '__AUTO__' as string,
  preferred_accounts: [] as string[],
  ai_fallback_enabled: false,
  auto_unarchive_enable: false,
  auto_unarchive_clean: true,
  auto_unarchive_clean_zipdir: true,
  tmdb_id: null as number | null,
  tmdb_media_type: 'tv' as 'tv' | 'movie',
  pattern: '',
  replace: '',
  ignore_extension: true,
  variety_episode_mode: '' as '' | 'slot' | 'per_file' | 'per_period',
  variety_extra_policy: '' as '' | 'same_season' | 'season00' | 'exclude',
  runweek_mode: 'manual' as 'auto' | 'manual',
  runweek: [] as number[],
  enddate: '',
  enabled: true,
  auto_update_115_shareurl: true,
  auto_search_enabled: false,
  auto_search_keep_manual: true,
  auto_search_trigger: 'both' as 'both' | 'on_missing' | 'scheduled' | 'when_outdated',
  auto_search_min_interval_minutes: 180,
  dedup_library_episodes: true,
  only_after_episode: null as number | null,
  auto_delete_on_complete: false,
  sync_task_uids: [] as string[],
  sort_index: 1 as number | null,
  startfid: '',
  update_subdir: '',
  update_subdir_resave_mode: 'none' as 'none' | 'resave' | 'resave_all',
  addition: {} as Record<string, Record<string, any>>,
})

// Preview state
const previewing = ref(false)
const previewError = ref('')
const previewItems = ref<SharePreviewItem[]>([])
const previewTotal = ref(0)
const showPreviewModal = ref(false)

// Path browser state
const showPathBrowser = ref(false)
const browsePath = ref('/')
const browseItems = ref<DriveBrowseItem[]>([])
const browseLoading = ref(false)
const browseError = ref('')

// TMDB search state
const showTmdbSearch = ref(false)
const tmdbQuery = ref('')
const tmdbSearching = ref(false)
const tmdbResults = ref<TMDBBrief[]>([])
const tmdbSearchConfigured = ref(true)

// StartFID picker state
const showStartfidPicker = ref(false)
const startfidItems = ref<SharePreviewItem[]>([])
const startfidLoading = ref(false)
const startfidError = ref('')

// UI state
const advancedOpen = ref(false)
const submitting = ref(false)

// Auto-preview state
const previewHint = ref('')
const autoPreviewTimer = ref<any>(null)
const autoLocateRunId = ref(0)
const skipNextShareurlAutoLocate = ref(false)
const savepathTouched = ref(false)
const savepathLastApplied = ref('')
const tmdbDetailCache = ref<Record<string, any>>({})
const categoryRulesCache = ref<CategoryRules | null>(null)
const monitorContextCache = ref<{ sources: MonitorSourceItem[]; jobs: OrganizeTaskItem[] } | null>(null)
const preferredAccountPicker = ref('')
const isInitializing = ref(false)

// Resource search dialog state
const showResourceSearch = ref(false)
const resourceSearchOpening = ref(false)
const resourceSearchQuery = ref('')

// ===== 备用分享链接 =====
/** 备用链接行（不含主链接）；主链接始终为 state.shareurl */
type BackupLinkRow = {
  url: string
  status: 'unknown' | 'ok' | 'invalid' | string
  reason?: string | null
  last_checked_at?: string | null
  /** 正在自动定位实际文件夹 */
  locating?: boolean
}
const backupLinks = ref<BackupLinkRow[]>([])
/** 链接列表上限（与后端 MAX_SHARE_LINKS 一致）：主链接 + 备用链接合计 */
const MAX_SHARE_LINKS = 10
const MAX_BACKUP_LINKS = MAX_SHARE_LINKS - 1
const backupOpen = ref(false)
const backupInput = ref('')
const backupChecking = ref(false)
const backupEditSnapshot = ref('')
/** 正在调用 activate 接口切换主链接的行序号 */
const promotingIndex = ref<number | null>(null)
const mainLinkStatus = ref<BackupLinkRow['status']>('unknown')
const mainLinkReason = ref<string | null>(null)

// 备用链接预览（与主链接预览一致，可选目录）
const backupPreviewVisible = ref(false)
const backupPreviewUrl = ref('')
/** 当前预览的备用链接行引用，供“使用当前文件夹”写回对应行 */
const backupPreviewRow = ref<BackupLinkRow | null>(null)

// 资源搜索打开来源：main=主链接旁搜索；backup=备用区搜索添加；replace:{index}=换链
const resourceSearchOrigin = ref<'main' | 'backup' | `replace:${number}`>('main')

const RESOURCE_ACTIONS_MAIN: ResourceSearchAction[] = [
  { key: 'replace_main', label: '替换主链接', min: 1, max: 1 },
  { key: 'append_backup', label: '添加到备用链接', min: 1 },
]
const RESOURCE_ACTIONS_BACKUP: ResourceSearchAction[] = [
  { key: 'append_backup', label: '添加到备用链接', min: 1 },
]
const RESOURCE_ACTIONS_REPLACE: ResourceSearchAction[] = [
  { key: 'replace_one', label: '替换此链接', min: 1, max: 1 },
]

const resourceSearchActions = computed(() => {
  const origin = resourceSearchOrigin.value
  if (origin === 'main') return RESOURCE_ACTIONS_MAIN
  if (origin === 'backup') return RESOURCE_ACTIONS_BACKUP
  return RESOURCE_ACTIONS_REPLACE
})

// Plugin expand state
const expandedPlugins = ref(new Set<string>())
function togglePluginExpand(key: string) {
  if (expandedPlugins.value.has(key)) expandedPlugins.value.delete(key)
  else expandedPlugins.value.add(key)
}
function isPluginEnabled(key: string): boolean {
  return key in state.addition
}
function togglePluginEnabled(key: string, event: Event) {
  const checked = (event.target as HTMLInputElement).checked
  if (checked) {
    const plugin = plugins.value.find(p => p.plugin_key === key)
    if (plugin) {
      state.addition = { ...state.addition, [key]: { ...(plugin.default_task_config || {}) } }
    } else {
      state.addition = { ...state.addition, [key]: {} }
    }
  } else {
    const { [key]: _, ...rest } = state.addition
    state.addition = rest
  }
}

// v2.39.13 / v2.41.4: 精简并人话化单任务命名规则选择（冗余老规则 $TV_REGEX/$TV_MAGIC/$SHOW_MAGIC/$SHOW_PRO/$VARIETY_SLOT 已由全站「识别与命名中心」与下方「🎭 综艺命名策略」取代，仅老任务已选时回显兼容）
const LEGACY_HIDDEN_RULE_KEYS = new Set(['$TV_REGEX', '$TV_MAGIC', '$SHOW_MAGIC', '$SHOW_PRO', '$VARIETY_SLOT'])
const RULE_FRIENDLY_META: Record<string, { label: string; desc: string; example: string }> = {
  '': {
    label: '跟随全站默认（推荐 · 留空）',
    desc: '自动套用「系统设置 → 识别与命名中心」里的全局命名风格、片名纠正词表、综艺槽位与特别篇策略，99% 追剧任务无需单独修改。',
    example: '示例：庆余年.S02E05.mkv（随全站设置自动同步）',
  },
  '$AUTO_MEDIA_TAGS': {
    label: '保留画质与多版本（4K / HDR / 杜比分开）',
    desc: '自动识别原文件名里的分辨率、HDR/杜比视界与帧率并保留到文件名中，避免同集 4K HDR 与 1080p SDR 撞名覆盖。',
    example: '示例：庆余年.S02E05.2160p.DV.HDR.mkv',
  },
  '$VARIETY_SLOT': {
    label: '综艺按期槽位重编（防 Emby 漏集）',
    desc: '专用于同一期带「上/下/加更版/抢鲜版/沉浸版」的国产综艺，将各版本自动映射为连续槽位集号，Emby/Infuse 刮削不再漏集。',
    example: '示例：后会友期.S01E0301.第3期.上.mp4',
  },
  '$BLACK_WORD': {
    label: '仅广告黑名单过滤（只筛选、不改名）',
    desc: '仅过滤分享目录里的推广广告、样本视频与宣传图，保留原文件原始名称，适合不需要重命名的合集/原盘目录。',
    example: '示例：过滤 宣传片/广告.mp4，正片原样保留',
  },
  '$TV_REGEX': {
    label: '兼容旧规则：标准剧集 SxxExx 改名',
    desc: '历史兼容规则（已由全站默认识别引擎完整覆盖），新任务建议切回「跟随全站默认」。',
    example: '示例：剧名.S01E05.mkv',
  },
  '$TV_MAGIC': {
    label: '兼容旧规则：通用剧集魔法改名',
    desc: '历史兼容规则（已由全站默认识别引擎完整覆盖），新任务建议切回「跟随全站默认」。',
    example: '示例：剧名.S01E05.mkv',
  },
  '$SHOW_MAGIC': {
    label: '兼容旧规则：综艺期数改名',
    desc: '历史兼容规则，新综艺推荐改用「跟随全站默认」或「综艺按期槽位重编」。',
    example: '示例：综艺.第5期.mp4',
  },
  '$SHOW_PRO': {
    label: '兼容旧规则：综艺日期+期数改名',
    desc: '历史兼容规则，新综艺推荐改用「跟随全站默认」或「综艺按期槽位重编」。',
    example: '示例：综艺.20261126.第5期.mp4',
  },
}

const builtinRules = computed(() => {
  const curPattern = String(state.pattern || '').trim()
  const fetched = (magicRegexData.value?.rules || [])
    .filter((r) => !LEGACY_HIDDEN_RULE_KEYS.has(r.key) || curPattern === r.key)
    .map((r) => {
      const meta = RULE_FRIENDLY_META[r.key]
      return {
        key: r.key,
        label: meta ? meta.label : (r.label || r.key),
        desc: meta ? meta.desc : `自定义正则规则（${r.key}），可在「系统设置 → 识别与命名中心 → 高级正则」编辑具体匹配逻辑。`,
        example: meta ? meta.example : (r.replace ? `替换模板：${r.replace}` : ''),
        pattern: r.pattern || '',
        replace: r.replace || '',
      }
    })
  return [
    {
      key: '',
      label: RULE_FRIENDLY_META[''].label,
      desc: RULE_FRIENDLY_META[''].desc,
      example: RULE_FRIENDLY_META[''].example,
      pattern: '',
      replace: '',
    },
    ...fetched,
  ]
})

// 依据当前 pattern/replace 或 $KEY 反查命中的规则，便于编辑已有任务时回显选择
const selectedRuleIdx = computed(() => {
  const rules = builtinRules.value
  const p = state.pattern || ''
  const r = state.replace || ''
  if (!p && !r) return 0
  const idx = rules.findIndex(
    (rule, i) => i > 0 && ((rule.key && p === rule.key && !r) || (rule.pattern === p && rule.replace === r)),
  )
  return idx >= 0 ? idx : 0
})

const DRAMA_VARIETY_MODE_DESC: Record<string, { title: string; example: string; desc: string }> = {
  '': {
    title: '跟随全局策略（与监控整理实时同步）',
    example: '在「监控整理 → 综艺命名策略」修改一次，追剧任务与监控整理同时生效。',
    desc: '留空自动读取全局综艺集号与加更策略；普通电视剧完全不受影响。',
  },
  slot: {
    title: 'Emby 槽位编号（slot · 推荐综艺）',
    example: '第3期上 → S01E0301 · 第3期下 → S01E0310 · 抢鲜版 → S01E0330 · 加更版 → S01E0340 · 先导片 → S01E0001',
    desc: '期号 × 100 + 档位偏移，与监控整理使用完全相同的 4 位槽位公式，乱序补发永不漂移、Emby 独立展示不折叠。',
  },
  per_file: {
    title: '每文件顺延（per_file · S01E01, E02…）',
    example: '第1期上 → S01E01 · 第1期下 → S01E02 · 第1期加更 → S01E03',
    desc: '每个文件占独立连续集号；若乱序入库集号可能与 TMDB 集数错位，新追更综艺更推荐 slot。',
  },
  per_period: {
    title: '每期同号（per_period · 默认兼容）',
    example: '第3期上 / 第3期下 / 第3期加更 → 均编为 S01E03（带「 - 上 / - 加更版」后缀防覆盖）',
    desc: '同期多版本共用同一集号，Emby 自动折叠为同集多版本下拉项。',
  },
}
const activeVarietyDesc = computed(() => DRAMA_VARIETY_MODE_DESC[state.variety_episode_mode] || DRAMA_VARIETY_MODE_DESC[''])
const hasCustomNamingOverride = computed(() =>
  Boolean(state.pattern.trim() || state.replace.trim() || state.variety_episode_mode || state.variety_extra_policy),
)

// v2.41.5: 彻底合并「命名与过滤预设」与「🎭 综艺命名策略」为唯一「命名方式」单入口
const unifiedNamingChoice = ref<string>('default')

const unifiedNamingOptions = computed(() => {
  const opts: Array<{ value: string; label: string; desc: string; example: string }> = [
    {
      value: 'default',
      label: '跟随全站默认（推荐 · 留空）',
      desc: '自动套用「系统设置 → 识别与命名中心」的全局命名风格、片名纠正词表、综艺与特别篇策略，99% 任务无需单独改动。',
      example: '示例：庆余年.S02E05.mkv（随全站设置自动同步）',
    },
    {
      value: 'variety',
      label: '🎭 单独自定义综艺命名策略',
      desc: '仅对当前综艺任务覆写期号编集（槽位/同号/顺延）或加更/衍生版处理（Season 00 / 跳过），不影响普通剧集与全站默认。',
      example: '展开下方 2 个选项按需选择即可',
    },
  ]
  for (let i = 1; i < builtinRules.value.length; i++) {
    const r = builtinRules.value[i]
    opts.push({
      value: `rule:${i}`,
      label: r.label,
      desc: r.desc,
      example: r.example,
    })
  }
  opts.push({
    value: 'custom_regex',
    label: '自定义正则改名（高级）',
    desc: '手动填写匹配正则（pattern）与替换模板（replace），适合极少数特殊命名的分享资源。',
    example: '示例：{TASKNAME}.{SXX}E{E}.{EXT}',
  })
  return opts
})

const selectedUnifiedNamingInfo = computed(
  () => unifiedNamingOptions.value.find((o) => o.value === unifiedNamingChoice.value) || unifiedNamingOptions.value[0],
)

function syncUnifiedNamingChoice() {
  const p = String(state.pattern || '').trim()
  const r = String(state.replace || '').trim()
  if (p || r) {
    const idx = selectedRuleIdx.value
    unifiedNamingChoice.value = idx > 0 ? `rule:${idx}` : 'custom_regex'
    return
  }
  if (state.variety_episode_mode || state.variety_extra_policy) {
    unifiedNamingChoice.value = 'variety'
    return
  }
  unifiedNamingChoice.value = 'default'
}

function handleUnifiedNamingChange(event: Event) {
  const val = String((event.target as HTMLSelectElement).value || 'default')
  unifiedNamingChoice.value = val
  if (val === 'default') {
    state.pattern = ''
    state.replace = ''
    state.variety_episode_mode = ''
    state.variety_extra_policy = ''
    return
  }
  if (val === 'variety') {
    state.pattern = ''
    state.replace = ''
    return
  }
  if (val === 'custom_regex') {
    state.variety_episode_mode = ''
    state.variety_extra_policy = ''
    return
  }
  if (val.startsWith('rule:')) {
    const idx = Number(val.slice(5))
    const rule = builtinRules.value[idx]
    if (rule) {
      state.variety_episode_mode = ''
      state.variety_extra_policy = ''
      if (rule.key) {
        state.pattern = rule.key
        state.replace = ''
      } else {
        state.pattern = rule.pattern
        state.replace = rule.replace
      }
    }
  }
}

watch(
  () => [props.open, props.editTask?.id, magicRegexData.value?.rules?.length] as const,
  ([isOpen]) => {
    if (isOpen) syncUnifiedNamingChoice()
  },
)

// Weekday options
const weekdays = [
  { value: 1, label: '一' },
  { value: 2, label: '二' },
  { value: 3, label: '三' },
  { value: 4, label: '四' },
  { value: 5, label: '五' },
  { value: 6, label: '六' },
  { value: 7, label: '日' },
]

// Helpers
function formatSize(bytes: number): string {
  if (!bytes) return ''
  if (bytes < 1024) return bytes + 'B'
  if (bytes < 1048576) return (bytes / 1024).toFixed(1) + 'KB'
  if (bytes < 1073741824) return (bytes / 1048576).toFixed(1) + 'MB'
  return (bytes / 1073741824).toFixed(2) + 'GB'
}

function formatTime(ts: any): string {
  if (!ts) return '-'
  try {
    const d = parseServerDate(ts)
    if (!d) return '-'
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')} ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
  } catch { return '-' }
}

// Sync state from editTask
/**
 * 已初始化的表单标识：避免弹窗打开期间任务列表 refetch（如“验证全部”/“设为主链接”触发
 * invalidateQueries 后新的 editTask 对象）重新初始化表单，把尚未保存的备用链接与链接状态覆盖掉。
 */
const initializedFormKey = ref('')

// v2.41.3: 保存路径双推荐胶囊状态（落转存目录优先 vs 直达媒体库）与偏好记忆
type SavepathRecommendMode = 'transfer' | 'library'
const SAVEPATH_PREF_STORAGE_KEY = 'casx:drama_savepath_mode'
function loadSavepathModePref(): SavepathRecommendMode {
  try {
    return localStorage.getItem(SAVEPATH_PREF_STORAGE_KEY) === 'library' ? 'library' : 'transfer'
  } catch {
    return 'transfer'
  }
}
const savepathModePref = ref<SavepathRecommendMode>(loadSavepathModePref())
const savepathCandidates = ref<{
  transfer: { path: string; source: string } | null
  library: { path: string; source: string } | null
}>({ transfer: null, library: null })

function clearTransientDialogState() {
  if (autoPreviewTimer.value) {
    clearTimeout(autoPreviewTimer.value)
    autoPreviewTimer.value = null
  }
  autoLocateRunId.value += 1
  previewHint.value = ''
  skipNextShareurlAutoLocate.value = false
  backupPreviewVisible.value = false
  backupPreviewRow.value = null
  backupPreviewUrl.value = ''
  expandedPlugins.value = new Set()
  savepathCandidates.value = { transfer: null, library: null }
}

onBeforeUnmount(() => {
  if (autoPreviewTimer.value) {
    clearTimeout(autoPreviewTimer.value)
    autoPreviewTimer.value = null
  }
})

watch(
  () => [props.open, props.editTask, props.presetTmdb] as const,
  ([open, task, preset]) => {
    if (!open) {
      initializedFormKey.value = ''
      clearTransientDialogState()
      return
    }
    const formKey = task?.id ? `task:${task.id}` : `new:${preset?.tmdb_id ?? ''}:${preset?.taskname ?? ''}`
    if (initializedFormKey.value === formKey) return
    initializedFormKey.value = formKey
    clearTransientDialogState()
    const shouldOpenTmdbSearch = !task && Boolean(preset?.open_tmdb_search)
    const nextTmdbQuery = shouldOpenTmdbSearch ? String(preset?.tmdb_search_query || preset?.taskname || '').trim() : ''
    if (task) {
      isInitializing.value = true
      state.taskname = task.taskname || ''
      state.shareurl = task.shareurl || ''
      state.savepath = task.savepath || ''
      state.account_choice = task.account_name ? String(task.account_name) : '__AUTO__'
      const prefRaw = (task.extra as any)?.preferred_accounts
      state.preferred_accounts = Array.isArray(prefRaw)
        ? prefRaw.map((x: any) => String(x || '').trim()).filter(Boolean)
        : []
      state.ai_fallback_enabled = Boolean((task.extra as any)?.ai_fallback_enabled)
      const uaAdd = (task.addition as any)?.auto_unarchive || {}
      state.auto_unarchive_enable = Boolean(uaAdd.enable || (task.extra as any)?.auto_unzip)
      state.auto_unarchive_clean = uaAdd.auto_clean !== undefined
        ? Boolean(uaAdd.auto_clean)
        : ((task.extra as any)?.auto_unzip_clean !== undefined ? Boolean((task.extra as any)?.auto_unzip_clean) : true)
      state.auto_unarchive_clean_zipdir = uaAdd.auto_clean_zipdir !== undefined
        ? Boolean(uaAdd.auto_clean_zipdir)
        : ((task.extra as any)?.auto_unzip_clean_dir !== undefined ? Boolean((task.extra as any)?.auto_unzip_clean_dir) : true)
      state.tmdb_id = task.tmdb_id ?? null
      state.tmdb_media_type = (task.tmdb_media_type as 'tv' | 'movie') || 'tv'
      state.pattern = task.pattern || ''
      state.replace = task.replace || ''
      state.ignore_extension = task.ignore_extension
      state.sort_index = task.sort_index ?? null
      state.startfid = task.startfid || ''
      state.update_subdir = task.update_subdir || ''
      state.enddate = task.enddate || ''
      state.enabled = task.enabled
      state.auto_update_115_shareurl = Boolean(task.extra?.auto_update_115_shareurl ?? true)
      const autoSearchRaw = (task.extra as any)?.auto_search || {}
      state.auto_search_enabled = Boolean(autoSearchRaw.enabled)
      state.auto_search_keep_manual = autoSearchRaw.keep_manual !== false
      state.auto_search_trigger = (autoSearchRaw.trigger || 'both') as any
      state.auto_search_min_interval_minutes =
        autoSearchRaw.min_interval_minutes !== undefined && autoSearchRaw.min_interval_minutes !== null
          ? Number(autoSearchRaw.min_interval_minutes)
          : 180
      state.dedup_library_episodes = (task.extra as any)?.dedup_library_episodes !== false
      state.variety_episode_mode = (String((task.extra as any)?.variety_episode_mode || '') as any) || ''
      state.variety_extra_policy = (String((task.extra as any)?.variety_extra_policy || '') as any) || ''
      syncUnifiedNamingChoice()
      const rawOnlyAfter = (task.extra as any)?.only_after_episode
      state.only_after_episode = rawOnlyAfter != null && Number(rawOnlyAfter) > 0 ? Number(rawOnlyAfter) : null
      state.auto_delete_on_complete = Boolean((task.extra as any)?.auto_delete_on_complete)
      state.update_subdir_resave_mode = String(task.extra?.update_subdir_resave_mode || 'none') as any
      const extra = task.extra || {}
      const rw = Array.isArray((extra as any).runweek) ? (extra as any).runweek : []
      state.runweek = rw.map((x: any) => Number(x)).filter((x: number) => x >= 1 && x <= 7)
      const savedMode = String((extra as any).runweek_mode || '').trim().toLowerCase()
      if (savedMode === 'auto' || savedMode === 'manual') {
        state.runweek_mode = savedMode
      } else if (task.tmdb_id && String(task.tmdb_media_type || '').toLowerCase() === 'tv' && !state.runweek.length) {
        // 历史任务：已关联 TMDB 剧集且未手动配置过更新日，默认自动模式
        state.runweek_mode = 'auto'
        nextTick(() => {
          applyAutoRunweekFromTmdb(Number(task.tmdb_id) || 0, 'tv').catch(() => {})
        })
      } else {
        state.runweek_mode = 'manual'
      }
      const taskUid = String(task.task_uid || '').trim()
      // Use the ordered sync_task_uids from the task response (backend returns them sorted by sort_order)
      const savedSyncUids = Array.isArray(task.sync_task_uids) ? task.sync_task_uids.map((u: any) => String(u || '').trim()).filter(Boolean) : []
      if (savedSyncUids.length > 0) {
        state.sync_task_uids = savedSyncUids
      } else {
        state.sync_task_uids = taskUid
          ? syncTasks.value
              .filter((st) => Array.isArray(st.drama_task_uids) && st.drama_task_uids.includes(taskUid))
              .map((st) => String(st.uid || '').trim())
              .filter(Boolean)
          : []
      }
      // Load addition from task
      initAdditionFromTask(task.addition)
      initShareLinksFromTask(task.shareurls, task.shareurl || '')
      nextTick(() => { isInitializing.value = false })
    } else {
      resetForm()
      if (preset) {
        state.taskname = preset.taskname || ''
        if (preset.shareurl) state.shareurl = String(preset.shareurl).trim()
        state.tmdb_id = preset.tmdb_id || null
        state.tmdb_media_type = preset.tmdb_media_type || 'tv'
        // 有TMDB关联时默认使用自动更新日模式
        if (preset.tmdb_id && preset.tmdb_media_type === 'tv') {
          state.runweek_mode = 'auto'
          nextTick(() => {
            applyAutoRunweekFromTmdb(Number(preset.tmdb_id) || 0, preset.tmdb_media_type || 'tv').catch(() => {})
          })
        }
      }
      initAdditionDefaults()
    }
    previewItems.value = []
    previewError.value = ''
    previewTotal.value = 0
    showPathBrowser.value = false
    showTmdbSearch.value = shouldOpenTmdbSearch
    tmdbQuery.value = nextTmdbQuery
    tmdbResults.value = []
    tmdbSearchConfigured.value = true
    showStartfidPicker.value = false
    showPreviewModal.value = false
    savepathTouched.value = Boolean(task)
    savepathLastApplied.value = ''
    autoLocateRunId.value += 1
    // 关闭资源搜索弹窗
    showResourceSearch.value = false
    if (shouldOpenTmdbSearch && nextTmdbQuery) {
      nextTick(() => {
        doTmdbSearch().catch(() => {})
      })
    }
  },
  { immediate: true },
)

function resetForm() {
  state.taskname = ''
  state.shareurl = ''
  state.savepath = ''
  state.account_choice = '__AUTO__'
  state.preferred_accounts = []
  state.ai_fallback_enabled = false
  state.auto_unarchive_enable = false
  state.auto_unarchive_clean = true
  state.auto_unarchive_clean_zipdir = true
  preferredAccountPicker.value = ''
  state.tmdb_id = null
  state.tmdb_media_type = 'tv'
  state.pattern = ''
  state.replace = ''
  state.ignore_extension = true
  state.runweek_mode = 'manual'
  state.runweek = []
  state.enddate = ''
  state.enabled = true
  state.auto_update_115_shareurl = true
  state.auto_search_enabled = false
  state.auto_search_keep_manual = true
  state.auto_search_trigger = 'both'
  state.auto_search_min_interval_minutes = 180
  state.dedup_library_episodes = true
  state.variety_episode_mode = ''
  state.variety_extra_policy = ''
  unifiedNamingChoice.value = 'default'
  state.only_after_episode = null
  state.auto_delete_on_complete = false
  state.sync_task_uids = []
  state.sort_index = 1
  state.startfid = ''
  state.update_subdir = ''
  state.update_subdir_resave_mode = 'none'
  state.addition = {}
  advancedOpen.value = false
  backupLinks.value = []
  backupOpen.value = false
  backupInput.value = ''
  mainLinkStatus.value = 'unknown'
  mainLinkReason.value = null
}

// ===== 备用链接管理 =====
/** 从任务回显多链接：首位（is_active）为主链接，其余为备用 */
function initShareLinksFromTask(links: TaskShareUrlItem[] | undefined | null, activeUrl: string) {
  const list = Array.isArray(links) ? links : []
  const active = String(activeUrl || '').trim()
  const mainRow = list.find((x) => x.url === active)
  mainLinkStatus.value = mainRow?.status || 'unknown'
  mainLinkReason.value = mainRow?.reason || null
  backupLinks.value = list
    .filter((x) => x.url && x.url !== active)
    .map((x) => ({ url: x.url, status: x.status || 'unknown', reason: x.reason || null, last_checked_at: x.last_checked_at || null }))
  backupOpen.value = backupLinks.value.length > 0
}

/** 当前已占用的链接集合（主链接 + 备用） */
function usedLinkSet(): Set<string> {
  const set = new Set<string>()
  const main = String(state.shareurl || '').trim()
  if (main) set.add(main)
  for (const row of backupLinks.value) set.add(row.url)
  return set
}

/** 同盘校验：备用链接必须与主链接同网盘类型 */
function isSameDriveAsMain(url: string): boolean {
  const main = String(state.shareurl || '').trim()
  if (!main) return true
  const mainDt = detectDriveTypeByUrl(main)
  const dt = detectDriveTypeByUrl(url)
  if (!mainDt || !dt) return false
  return String(mainDt) === String(dt)
}

function appendBackupLinks(urls: string[]): number {
  const used = usedLinkSet()
  let added = 0
  let skippedDup = 0
  let skippedDrive = 0
  let skippedLimit = 0
  const addedRows: BackupLinkRow[] = []
  for (const raw of urls) {
    const url = String(raw || '').trim()
    if (!url) continue
    if (used.has(url)) {
      skippedDup += 1
      continue
    }
    if (!isSameDriveAsMain(url)) {
      skippedDrive += 1
      continue
    }
    if (backupLinks.value.length >= MAX_BACKUP_LINKS) {
      skippedLimit += 1
      continue
    }
    used.add(url)
    backupLinks.value.push({ url, status: 'unknown', reason: null, last_checked_at: null })
    // 持行对象引用（而非行号）：异步定位期间用户可能移动/删除其它行
    addedRows.push(backupLinks.value[backupLinks.value.length - 1])
    added += 1
  }
  if (skippedDup) toast.error(`已跳过 ${skippedDup} 个重复链接`)
  if (skippedDrive) toast.error(`已跳过 ${skippedDrive} 个不同网盘类型的链接`)
  if (skippedLimit) toast.error(`备用链接最多 ${MAX_BACKUP_LINKS} 个，已跳过 ${skippedLimit} 个`)
  if (added) {
    backupOpen.value = true
    toast.success(`已添加 ${added} 个备用链接`)
    // 与主链接一致：新增后自动定位到实际文件夹（若用户在预览详情已手动选定子目录则尊重所选目录）
    for (const row of addedRows) {
      if (!/[?&#]fid=/i.test(row.url) && !/#\/list\/share\//i.test(row.url)) {
        locateBackupLink(row).catch(() => {})
      }
    }
  }
  return added
}

/** 自动定位到实际文件夹：先按 resolved_pdir_fid 重写链接，再对单目录下钻一层 */
async function resolveShareurlFolder(rawUrl: string): Promise<string> {
  const url = String(rawUrl || '').trim()
  if (!url) return url
  const accountName = state.account_choice !== '__AUTO__' ? state.account_choice : null
  let resolved = url
  try {
    const batchRes = await previewShareBatch({ shareurls: [url], account_name: accountName })
    const row = (batchRes.items || []).find((x) => String(x.shareurl || '').trim() === url)
    if (row && row.ok) {
      const fid = String((row as any).pdir_fid || (row as any).resolved_pdir_fid || '').trim()
      // 排除根目录与路径型 fid（如百度的 '/'）：无需/无法重写链接
      if (fid && fid !== '0' && fid !== 'root' && !fid.includes('/')) {
        const next = getShareurl(url, { fid })
        if (next) resolved = next
      }
    }
  } catch {
    return resolved
  }
  try {
    const res = await previewShare(buildPreviewParams({ shareurl: resolved }))
    const items = res.items || []
    if (items.length === 1 && items[0].is_dir) {
      const deep = getShareurl(resolved, { fid: items[0].fid })
      if (deep && deep !== resolved) resolved = deep
    }
  } catch { /* 定位失败保持原链接 */ }
  return resolved
}

/**
 * 对指定备用链接执行自动定位；定位后链接变化则重置校验状态。
 * 按行对象引用操作（不用行号）：异步期间用户上下移/删除其它行时，行号会漂移，
 * 导致 locating 标志被写到错误行上，使那一行永远停在“定位中”且按钮被禁用。
 */
async function locateBackupLink(row: BackupLinkRow) {
  if (!row || !row.url.trim()) return
  const origin = row.url
  row.locating = true
  try {
    const resolved = await resolveShareurlFolder(origin)
    // 定位期间该行可能已被删除或链接被改，仅在仍存在且未变时写回
    if (!backupLinks.value.includes(row) || row.url !== origin) return
    if (resolved && resolved !== origin) {
      const used = usedLinkSet()
      used.delete(origin)
      if (used.has(resolved)) {
        toast.error('自动定位后的链接与已有链接重复，已保留原链接')
        return
      }
      row.url = resolved
      row.status = 'unknown'
      row.reason = null
      row.last_checked_at = null
    }
  } finally {
    row.locating = false
  }
}

/** 备用链接手工编辑完成：同盘/去重校验后重置状态并自动定位 */
function onBackupUrlEdited(index: number, previous: string) {
  const row = backupLinks.value[index]
  if (!row) return
  const url = String(row.url || '').trim()
  row.url = url
  if (!url) {
    row.url = previous
    return
  }
  if (url === previous) return
  const duplicated = [String(state.shareurl || '').trim(), ...backupLinks.value.filter((_x, i) => i !== index).map((x) => x.url)]
    .filter(Boolean)
    .includes(url)
  if (duplicated) {
    toast.error('该链接已存在')
    row.url = previous
    return
  }
  if (!isSameDriveAsMain(url)) {
    toast.error('备用链接必须与主链接同网盘类型')
    row.url = previous
    return
  }
  row.status = 'unknown'
  row.reason = null
  row.last_checked_at = null
}

function addBackupFromInput() {
  const url = backupInput.value.trim()
  if (!url) return
  if (!state.shareurl.trim()) {
    state.shareurl = url
    mainLinkStatus.value = 'unknown'
    mainLinkReason.value = null
    backupInput.value = ''
    toast.success('已设为当前主分享链接')
    return
  }
  if (backupLinks.value.length >= MAX_BACKUP_LINKS) {
    toast.error(`备用链接最多 ${MAX_BACKUP_LINKS} 个`)
    return
  }
  if (appendBackupLinks([url])) backupInput.value = ''
}

function removeBackupLink(index: number) {
  backupLinks.value.splice(index, 1)
}

function moveBackupLink(index: number, direction: -1 | 1) {
  const target = index + direction
  if (target < 0 || target >= backupLinks.value.length) return
  const arr = [...backupLinks.value]
  const [row] = arr.splice(index, 1)
  arr.splice(target, 0, row)
  backupLinks.value = arr
}

/** 将备用链接提升为主链接（仅调整表单状态） */
function applyPromoteLocally(index: number) {
  const row = backupLinks.value[index]
  if (!row) return
  const oldMain = String(state.shareurl || '').trim()
  const oldStatus = mainLinkStatus.value
  const oldReason = mainLinkReason.value
  skipNextShareurlAutoLocate.value = true
  state.shareurl = row.url
  // startfid 是旧主链接内的文件 fid，换主链接后已失效
  state.startfid = ''
  mainLinkStatus.value = row.status
  mainLinkReason.value = row.reason || null
  const arr = [...backupLinks.value]
  arr.splice(index, 1)
  if (oldMain) arr.unshift({ url: oldMain, status: oldStatus, reason: oldReason, last_checked_at: null })
  backupLinks.value = arr.slice(0, MAX_BACKUP_LINKS)
}

/**
 * 设为主链接：链接已存在于已保存任务时调 activate 接口立即生效（同时清空封禁、写审计）；
 * 尚未保存的链接只能先在表单内调整，保存后生效。
 */
async function promoteBackupLink(index: number) {
  const row = backupLinks.value[index]
  if (!row) return
  const taskId = Number(props.editTask?.id) || 0
  const persisted = (props.editTask?.shareurls || []).some((x) => x.url === row.url)
  if (taskId > 0 && persisted) {
    promotingIndex.value = index
    try {
      await activateShareUrlMutation.mutateAsync({ taskId, shareurl: row.url })
      applyPromoteLocally(index)
      mainLinkStatus.value = 'ok'
      mainLinkReason.value = null
      toast.success('已切换为主链接（已生效）')
    } catch (e: any) {
      toast.error(e?.message || '切换主链接失败')
    } finally {
      promotingIndex.value = null
    }
    return
  }
  applyPromoteLocally(index)
  toast.success('已设为主链接，保存后生效')
}

function openBackupPreview(row: BackupLinkRow) {
  if (!row || !row.url.trim()) return
  backupPreviewRow.value = row
  backupPreviewUrl.value = row.url
  backupPreviewVisible.value = true
}

/** 备用链接预览弹窗“使用当前文件夹”：将选中目录写回该条备用链接 */
function onPickBackupFolder(payload: { root: boolean; pdir_fid?: string; name?: string }) {
  const row = backupPreviewRow.value
  if (!row || !backupLinks.value.includes(row)) {
    backupPreviewVisible.value = false
    return
  }
  const baseUrl = row.url.trim()
  const nextUrl = payload.root
    ? stripShareurlSubdir(baseUrl)
    : (String(payload.pdir_fid || '').trim() ? getShareurl(baseUrl, { fid: String(payload.pdir_fid), name: payload.name }) : baseUrl)
  if (!nextUrl) return
  if (nextUrl !== baseUrl) {
    const duplicated = [String(state.shareurl || '').trim(), ...backupLinks.value.filter((x) => x !== row).map((x) => x.url)]
      .filter(Boolean)
      .includes(nextUrl)
    if (duplicated) {
      toast.error('该目录对应的链接已存在')
      backupPreviewVisible.value = false
      return
    }
    row.url = nextUrl
    row.status = 'unknown'
    row.reason = null
    row.last_checked_at = null
  }
  toast.success(payload.root ? '已使用分享根目录' : `已选择当前目录: ${payload.name || ''}`)
  backupPreviewVisible.value = false
}

/** 预览上下文：供只读预览复算重命名结果 */
const sharePreviewContext = computed(() => ({
  taskname: state.taskname || undefined,
  pattern: state.pattern || null,
  replace: state.replace || null,
  sort_index: state.sort_index ?? null,
  savepath: state.savepath || null,
  ignore_extension: state.ignore_extension ?? null,
  update_subdir: state.update_subdir || null,
  startfid: state.startfid || null,
  tmdb_id: state.tmdb_id ?? null,
  tmdb_media_type: state.tmdb_media_type || null,
  account_name: state.account_choice !== '__AUTO__' ? state.account_choice : null,
  variety_episode_mode: state.variety_episode_mode || null,
  variety_extra_policy: state.variety_extra_policy || null,
  allow_archives: Boolean(state.auto_unarchive_enable),
}))

function statusLabel(status: string): string {
  if (status === 'ok') return '可用'
  if (status === 'invalid') return '失效'
  return '未验证'
}

function statusClass(status: string): string {
  if (status === 'ok') return 'border-green-200 bg-green-50 text-green-600'
  if (status === 'invalid') return 'border-red-200 bg-red-50 text-red-500'
  return 'text-[hsl(var(--muted-foreground))]'
}

/** 验证全部链接：编辑态走后端接口落库，新建态仅前端展示 */
async function checkAllShareLinks() {
  const main = String(state.shareurl || '').trim()
  if (!main) {
    toast.error('请先填写主分享链接')
    return
  }
  backupChecking.value = true
  try {
    const urls = [main, ...backupLinks.value.map((x) => x.url).filter(Boolean)]
    const applyResults = (rows: { url: string; ok: boolean; message?: string | null }[]) => {
      const map = new Map(rows.map((x) => [String(x.url || '').trim(), x]))
      const mainRow = map.get(main)
      if (mainRow) {
        mainLinkStatus.value = mainRow.ok ? 'ok' : 'invalid'
        mainLinkReason.value = mainRow.ok ? null : (mainRow.message || null)
      }
      backupLinks.value = backupLinks.value.map((row) => {
        const hit = map.get(row.url)
        if (!hit) return row
        return { ...row, status: hit.ok ? 'ok' : 'invalid', reason: hit.ok ? null : (hit.message || null) }
      })
    }
    if (isEditing.value && props.editTask?.id) {
      // 传入表单当前列表：尚未保存的备用链接也能拿到验证结果（已保存的同时落库）
      const res = await checkShareUrlsMutation.mutateAsync({ taskId: props.editTask.id, shareurls: urls })
      applyResults((res.items || []).map((x) => ({ url: x.url, ok: x.ok, message: x.message })))
    } else {
      const res = await previewShareBatch({ shareurls: urls, account_name: state.account_choice !== '__AUTO__' ? state.account_choice : null })
      applyResults((res.items || []).map((x) => ({ url: String(x.shareurl || '').trim(), ok: Boolean(x.ok), message: x.message })))
    }
    toast.success('链接验证完成')
  } catch (e: any) {
    toast.error(e?.message || '链接验证失败')
  } finally {
    backupChecking.value = false
  }
}

function extractRunweekFromTmdbDetail(detail: any) {
  const raw: any[] = Array.isArray(detail?.episode_weekdays) && detail.episode_weekdays.length
    ? detail.episode_weekdays
    : Array.isArray(detail?.update_weekdays)
      ? detail.update_weekdays
      : []
  const normalized = raw
    .map((x) => Number(x))
    .filter((x): x is number => Number.isFinite(x) && x >= 1 && x <= 7)
  return Array.from(new Set<number>(normalized)).sort((a, b) => a - b)
}

async function applyAutoRunweekFromTmdb(tmdbId: number, mediaType: 'tv' | 'movie') {
  if (mediaType !== 'tv' || tmdbId <= 0) {
    state.runweek_mode = 'manual'
    state.runweek = []
    return
  }
  state.runweek_mode = 'auto'
  try {
    const detail = await fetchTMDBDetail('tv', tmdbId)
    state.runweek = extractRunweekFromTmdbDetail(detail)
  } catch {
    state.runweek = []
  }
}

function initAdditionDefaults() {
  const addition: Record<string, Record<string, any>> = {}
  for (const plugin of plugins.value) {
    addition[plugin.plugin_key] = { ...(plugin.default_task_config || {}) }
  }
  state.addition = addition
}

function initAdditionFromTask(taskAddition: Record<string, any> | undefined | null) {
  const addition: Record<string, Record<string, any>> = {}
  for (const plugin of plugins.value) {
    if (taskAddition && taskAddition[plugin.plugin_key]) {
      addition[plugin.plugin_key] = { ...(plugin.default_task_config || {}), ...taskAddition[plugin.plugin_key] }
    } else {
      addition[plugin.plugin_key] = { ...(plugin.default_task_config || {}) }
    }
  }
  state.addition = addition
}

// Watch savepath manual edits
watch(() => state.savepath, (newVal) => {
  if (newVal && newVal !== savepathLastApplied.value) {
    savepathTouched.value = true
  }
})

// ===== Share URL Helpers =====
function getShareurl(shareurl: string, dir?: { fid?: string; name?: string }) {
  return buildSubdirShareurl(shareurl, dir)
}

/** 将提取码安全写入分享链接（兼容带 # hash 的 139/夸克链接及 ?link_id 裸查询链接） */
function mergeShareurlPasscode(rawUrl: string, passcode: string): string {
  const url = String(rawUrl || '').trim()
  const code = String(passcode || '').trim()
  if (!url || !code) return url
  // 已有相同密码参数则不重复拼接
  const existing = url.match(/(?:[?&#](?:pwd|passwd|passcode|accessCode|access_code|code)=)([A-Za-z0-9]{2,16})/i)
  if (existing && existing[1].toLowerCase() === code.toLowerCase()) return url
  // 将文本中的明文“提取码: xxxx”先留给后续，优先以标准 query ?pwd= / &pwd= 写入 hash 前
  const hashIdx = url.indexOf('#')
  const beforeHash = hashIdx >= 0 ? url.slice(0, hashIdx) : url
  const hashPart = hashIdx >= 0 ? url.slice(hashIdx) : ''
  // 若 hash 前已有 pwd/passwd/passcode/accessCode 参数，直接替换
  const replaced = beforeHash.replace(
    /([?&])(pwd|passwd|passcode|accessCode|access_code|code)=[^&#]*/i,
    `$1pwd=${encodeURIComponent(code)}`,
  )
  if (replaced !== beforeHash) return `${replaced}${hashPart}`
  const sep = beforeHash.includes('?') ? '&' : '?'
  return `${beforeHash}${sep}pwd=${encodeURIComponent(code)}${hashPart}`
}

function onMainPasscodeApplied(passcode: string) {
  const current = String(state.shareurl || '').trim()
  if (!current || !passcode) return
  const merged = mergeShareurlPasscode(current, passcode)
  if (merged !== current) {
    skipNextShareurlAutoLocate.value = true
    state.shareurl = merged
    toast.success(`已自动将提取码写入分享链接，转存时将直接携带`)
  }
}

function onBackupPasscodeApplied(passcode: string) {
  const row = backupPreviewRow.value
  if (!row || !passcode) return
  const merged = mergeShareurlPasscode(row.url, passcode)
  if (merged !== row.url) {
    row.url = merged
    toast.success(`已自动将提取码写入该备用链接`)
  }
}

// ===== 多网盘优先队列（v2.40.0） =====
const availablePreferredAccounts = computed(() => {
  const chosen = new Set(state.preferred_accounts)
  return activeAccounts.value.filter((a) => !chosen.has(String(a.name)))
})

function accountDriveType(name: string): string {
  const acc = (accountsData.value || []).find((a) => String(a.name) === String(name))
  return String(acc?.drive_type || '').trim()
}

function addPreferredAccount(name?: string) {
  const target = String(name ?? preferredAccountPicker.value).trim()
  if (!target) return
  if (!state.preferred_accounts.includes(target)) {
    state.preferred_accounts.push(target)
  }
  preferredAccountPicker.value = ''
}

function movePreferredAccount(index: number, delta: -1 | 1) {
  const next = index + delta
  if (next < 0 || next >= state.preferred_accounts.length) return
  const arr = [...state.preferred_accounts]
  const [item] = arr.splice(index, 1)
  arr.splice(next, 0, item)
  state.preferred_accounts = arr
}

function removePreferredAccount(index: number) {
  state.preferred_accounts.splice(index, 1)
}

function normalizeSavepath(value: string) {
  const s = String(value || '').trim()
  if (!s) return ''
  const normalized = `/${s}`.replace(/\/+/g, '/')
  return normalized.length > 1 ? normalized.replace(/\/+$/, '') : normalized
}

function currentDriveType() {
  if (state.account_choice !== '__AUTO__') {
    const acc = (accountsData.value || []).find(a => String(a.name) === state.account_choice)
    if (acc) return String(acc.drive_type || '').trim() || null
  }
  const dt = detectDriveTypeByUrl(state.shareurl)
  if (dt) return String(dt)
  if (state.preferred_accounts.length > 0) {
    const pref = (accountsData.value || []).find(a => String(a.name) === state.preferred_accounts[0])
    if (pref) return String(pref.drive_type || '').trim() || null
  }
  return null
}

function categoryFromTmdb(mt: string, detail: any) {
  const mediaType = String(mt || '').toLowerCase()
  if (mediaType === 'movie') return '电影'
  const genres = Array.isArray(detail?.genres) ? detail.genres : []
  const ids = new Set<number>()
  const names = new Set<string>()
  for (const g of genres) {
    const id = Number((g as any)?.id)
    if (Number.isFinite(id) && id > 0) ids.add(id)
    const n = String((g as any)?.name || '').trim().toLowerCase()
    if (n) names.add(n)
  }
  const hasAnime = ids.has(16) || Array.from(names).some(n => n.includes('animation') || n.includes('动画'))
  if (hasAnime) return '动漫'
  const varietyIds = new Set([10764, 10767, 10763])
  const hasVariety = Array.from(varietyIds).some(id => ids.has(id)) || Array.from(names).some(n => n.includes('reality') || n.includes('talk') || n.includes('真人秀') || n.includes('脱口秀'))
  if (hasVariety) return '综艺'
  return '电视剧'
}

function ensureCategorySegment(base: string, category: string) {
  const p = normalizeSavepath(base)
  const c = String(category || '').trim()
  if (!p || !c) return p
  const segs = p.split('/').filter(Boolean)
  if (segs.includes(c)) return p
  return normalizeSavepath(`${p}/${c}`)
}

function yearFromTmdbDetail(mt: string, detail: any) {
  const mediaType = String(mt || '').toLowerCase()
  const raw = mediaType === 'movie' ? String(detail?.release_date || '') : String(detail?.first_air_date || '')
  if (raw.length >= 4 && /^\d{4}/.test(raw)) return Number(raw.slice(0, 4))
  return null
}

function appendYearSuffix(name: string, year: number | null) {
  const n = String(name || '').trim()
  if (!n) return ''
  if (!year || !Number.isFinite(year) || year < 1900 || year > 2100) return n
  if (/\(\d{4}\)\s*$/.test(n)) return n
  return `${n}(${year})`
}

async function getTmdbDetailForCurrent() {
  const id = Number(state.tmdb_id) || 0
  const mt = String(state.tmdb_media_type || '').toLowerCase()
  if (id <= 0 || (mt !== 'movie' && mt !== 'tv')) return null
  const key = `${mt}:${id}`
  if (tmdbDetailCache.value[key]) return tmdbDetailCache.value[key]
  try {
    const detail = await fetchTMDBDetail(mt as any, id)
    // 后端返回 {media_type, data:{...}} 包裹结构，解包后供调用方直接取 name/genres 等字段
    const flat = (detail as any)?.data && typeof (detail as any).data === 'object' ? (detail as any).data : detail
    tmdbDetailCache.value[key] = flat
    return flat
  } catch {
    tmdbDetailCache.value[key] = null
    return null
  }
}

async function loadCategoryRulesCached(): Promise<CategoryRules | null> {
  if (categoryRulesCache.value) return categoryRulesCache.value
  try {
    categoryRulesCache.value = await fetchCategoryRules()
    return categoryRulesCache.value
  } catch {
    return null
  }
}

async function loadMonitorContextCached(): Promise<{ sources: MonitorSourceItem[]; jobs: OrganizeTaskItem[] }> {
  if (monitorContextCache.value) return monitorContextCache.value
  try {
    const [sources, jobs] = await Promise.all([
      fetchMonitorSources().catch(() => [] as MonitorSourceItem[]),
      fetchOrganizeTasks().catch(() => [] as OrganizeTaskItem[]),
    ])
    monitorContextCache.value = { sources, jobs }
    return monitorContextCache.value
  } catch {
    return { sources: [], jobs: [] }
  }
}

function matchCategoryRuleTarget(mt: string, detail: any, rules: CategoryRules | null): string {
  if (!rules) return ''
  const bucket = mt === 'movie' ? (rules.movie || []) : (rules.tv || [])
  if (!bucket.length) return ''
  const genreIds = new Set<number>(
    (Array.isArray(detail?.genres) ? detail.genres : [])
      .map((g: any) => Number(g?.id))
      .filter((id: number) => Number.isFinite(id) && id > 0),
  )
  const origLang = String(detail?.original_language || '').trim().toLowerCase()
  const countries = new Set<string>(
    (Array.isArray(detail?.origin_country) ? detail.origin_country : [])
      .map((c: any) => String(c || '').trim().toUpperCase())
      .filter(Boolean),
  )
  for (const rule of bucket) {
    const m = rule.match
    if (!m || Object.keys(m).length === 0) {
      return normalizeSavepath(rule.target)
    }
    let matched = true
    if (Array.isArray(m.genre_ids) && m.genre_ids.length > 0) {
      const want = m.genre_ids.map((x) => Number(x))
      if (!want.some((id) => genreIds.has(id))) matched = false
    }
    if (matched && Array.isArray(m.original_language) && m.original_language.length > 0) {
      const langs = m.original_language.map((x) => String(x).trim().toLowerCase())
      if (!origLang || !langs.includes(origLang)) matched = false
    }
    if (matched && Array.isArray(m.origin_country) && m.origin_country.length > 0) {
      const cs = m.origin_country.map((x) => String(x).trim().toUpperCase())
      if (!cs.some((c) => countries.has(c))) matched = false
    }
    if (matched && rule.target) {
      return normalizeSavepath(rule.target)
    }
  }
  return ''
}

function resolveTargetAccountForRecommend(dt: string | null) {
  const list = accountsData.value || []
  const chosenAcc = state.account_choice !== '__AUTO__'
    ? state.account_choice
    : (state.preferred_accounts[0] || '')
  if (chosenAcc) {
    const exact = list.find((a) => String(a.name) === chosenAcc)
    if (exact) return exact
  }
  if (dt) {
    const sameType = list.filter((a) => String(a.drive_type || '').trim() === dt && a.enabled !== false)
    if (sameType.length) return sameType[0]
    const anySame = list.find((a) => String(a.drive_type || '').trim() === dt)
    if (anySame) return anySame
  }
  return null
}

function findDriveTransferRoot(
  dt: string | null,
  sources: MonitorSourceItem[],
): { root: string; source: string } {
  const list = accountsData.value || []
  const targetAcc = resolveTargetAccountForRecommend(dt)
  const chosenName = targetAcc ? String(targetAcc.name) : ''

  // 1) 优先取当前账号自身配置的「默认转存目录」（零监控依赖）
  if (targetAcc) {
    const accTransfer = normalizeSavepath(String((targetAcc.config as any)?.default_transfer_dir || ''))
    if (accTransfer && accTransfer !== '/') {
      return { root: accTransfer, source: `${targetAcc.name} 默认转存目录` }
    }
  }
  // 2) 其次取当前账号关联的监控整理源目录
  if (chosenName) {
    const src = sources.find(
      (s) => s.source_type === 'account' && s.account_name === chosenName && normalizeSavepath(s.dir_path) && normalizeSavepath(s.dir_path) !== '/',
    )
    if (src) {
      return { root: normalizeSavepath(src.dir_path), source: `${chosenName} 监控源目录` }
    }
  }
  // 3) 其次取同网盘类型其他启用账号的默认转存目录或监控源
  if (dt) {
    const dtAccounts = list.filter((a) => String(a.drive_type || '').trim() === dt && a.enabled !== false)
    for (const a of dtAccounts) {
      const p = normalizeSavepath(String((a.config as any)?.default_transfer_dir || ''))
      if (p && p !== '/') return { root: p, source: `${a.name} 默认转存目录` }
    }
    const dtNames = new Set(dtAccounts.map((a) => String(a.name)))
    const src = sources.find(
      (s) => s.source_type === 'account' && s.account_name && dtNames.has(s.account_name) && normalizeSavepath(s.dir_path) && normalizeSavepath(s.dir_path) !== '/',
    )
    if (src) {
      return { root: normalizeSavepath(src.dir_path), source: `${src.account_name} 监控源目录` }
    }
  }
  return { root: '', source: '' }
}

function findDriveLibraryRoot(
  dt: string | null,
  sources: MonitorSourceItem[],
  jobs: OrganizeTaskItem[],
): { root: string; source: string } {
  const list = accountsData.value || []
  const targetAcc = resolveTargetAccountForRecommend(dt)
  const chosenName = targetAcc ? String(targetAcc.name) : ''

  // 1) 优先取当前账号自身配置的「默认媒体库根目录」
  if (targetAcc) {
    const accLib = normalizeSavepath(String((targetAcc.config as any)?.default_library_root || ''))
    if (accLib && accLib !== '/') {
      return { root: accLib, source: `${targetAcc.name} 默认媒体库` }
    }
  }
  // 2) 其次取同账号 / 同网盘类型的监控整理目标库
  const sourceById = new Map<number, MonitorSourceItem>()
  for (const s of sources) sourceById.set(s.id, s)
  if (chosenName) {
    for (const j of jobs) {
      const s = sourceById.get(j.source_id)
      const tr = normalizeSavepath(j.target_root)
      if (s && s.account_name === chosenName && tr && tr !== '/') {
        return { root: tr, source: `${chosenName} 监控目标库` }
      }
    }
  }
  if (dt) {
    const dtAccounts = list.filter((a) => String(a.drive_type || '').trim() === dt && a.enabled !== false)
    for (const a of dtAccounts) {
      const p = normalizeSavepath(String((a.config as any)?.default_library_root || ''))
      if (p && p !== '/') return { root: p, source: `${a.name} 默认媒体库` }
    }
    const dtNames = new Set(dtAccounts.map((a) => String(a.name)))
    for (const j of jobs) {
      const s = sourceById.get(j.source_id)
      const tr = normalizeSavepath(j.target_root)
      if (s && s.account_name && dtNames.has(s.account_name) && tr && tr !== '/') {
        return { root: tr, source: `${s.account_name} 监控目标库` }
      }
    }
  }
  return { root: '', source: '' }
}

function applySavepathCandidate(mode: SavepathRecommendMode, showToast = false) {
  const picked = mode === 'transfer' ? savepathCandidates.value.transfer : savepathCandidates.value.library
  if (!picked?.path) return
  savepathModePref.value = mode
  try {
    localStorage.setItem(SAVEPATH_PREF_STORAGE_KEY, mode)
  } catch {
    // ignore storage quota errors
  }
  state.savepath = picked.path
  savepathLastApplied.value = picked.path
  savepathTouched.value = false
  if (showToast) {
    toast.success(`已切换为${mode === 'transfer' ? '落转存目录' : '直达媒体库'}：${picked.path}`)
  }
}

async function autoFillSavepath(runId: number, opts: { force?: boolean } = {}) {
  const force = Boolean(opts.force)
  const dt = currentDriveType()
  if (!dt && !state.tmdb_id && !state.taskname.trim()) return

  const [detail, rules, monitorCtx] = await Promise.all([
    getTmdbDetailForCurrent(),
    loadCategoryRulesCached(),
    loadMonitorContextCached(),
  ])
  if (runId !== autoLocateRunId.value) return

  const mt = String(state.tmdb_media_type || '').toLowerCase()
  const category = categoryFromTmdb(mt, detail)
  const titleFromTmdb = String(detail?.name || detail?.title || '').trim()
  const baseNameSeg = String(state.taskname || '').trim() || titleFromTmdb
  const year = yearFromTmdbDetail(mt, detail)
  const nameSeg = appendYearSuffix(baseNameSeg, year)
  if (!nameSeg) return

  // 1) 计算「落转存目录」候选（默认首选：先落转存目录，交给监控整理统一分类入库）
  const transferInfo = findDriveTransferRoot(dt, monitorCtx.sources)
  const transferCandidate = transferInfo.root
    ? { path: normalizeSavepath(`${transferInfo.root}/${nameSeg}`), source: transferInfo.source }
    : null

  // 2) 计算「直达媒体库」候选（按账号默认媒体库 / 监控目标库 + 分类规则推导，彻底不抄历史任务防套娃）
  const libInfo = findDriveLibraryRoot(dt, monitorCtx.sources, monitorCtx.jobs)
  const ruleTarget = matchCategoryRuleTarget(mt, detail, rules)
  let libRoot = ''
  if (ruleTarget) {
    if (libInfo.root && ruleTarget.startsWith('/媒体库/') && libInfo.root !== '/媒体库') {
      libRoot = normalizeSavepath(`${libInfo.root}${ruleTarget.slice('/媒体库'.length)}`)
    } else if (libInfo.root && ruleTarget === '/媒体库') {
      libRoot = libInfo.root
    } else {
      libRoot = ruleTarget
    }
  } else if (libInfo.root) {
    libRoot = ensureCategorySegment(libInfo.root, category)
  } else {
    libRoot = normalizeSavepath(`/媒体库/${category}`)
  }
  const libraryCandidate = libRoot
    ? {
        path: normalizeSavepath(`${libRoot}/${nameSeg}`),
        source: libInfo.source ? `${libInfo.source} + 分类规则` : '默认分类规则',
      }
    : null

  savepathCandidates.value = {
    transfer: transferCandidate,
    library: libraryCandidate,
  }

  // 编辑已有任务或用户已手改路径时，仅刷新下方双胶囊备选，不强行覆盖输入框（除非用户主动点「推荐路径」）
  if (!force) {
    if (isEditing.value) return
    if (savepathTouched.value) return
    const currentSave = String(state.savepath || '').trim()
    if (currentSave && currentSave !== savepathLastApplied.value) return
  }

  // 默认按记住的偏好填充（默认优先「落转存目录」，若当前账号未配转存目录则自动回退「直达媒体库」）
  const chosen =
    savepathModePref.value === 'library'
      ? (libraryCandidate || transferCandidate)
      : (transferCandidate || libraryCandidate)
  if (!chosen?.path) return

  state.savepath = chosen.path
  savepathLastApplied.value = chosen.path
  savepathTouched.value = false
  if (force) {
    toast.success(`已推荐保存路径（${chosen.source}）：${chosen.path}`)
  }
}

function triggerAutoFillSavepath(force = false) {
  autoLocateRunId.value += 1
  const runId = autoLocateRunId.value
  autoFillSavepath(runId, { force }).catch(() => {})
}

// 切换网盘账号或优先网盘后，如未手改保存路径则自动重算对应网盘的路径
watch(
  () => [state.account_choice, state.preferred_accounts[0] || ''],
  () => {
    if (isInitializing.value) return
    if (!state.tmdb_id && !state.taskname.trim()) return
    triggerAutoFillSavepath(false)
  },
)

// Auto-preview: watch shareurl changes with debounce
watch(() => state.shareurl, (newUrl, oldUrl) => {
  if (isInitializing.value) return
  if (autoPreviewTimer.value) clearTimeout(autoPreviewTimer.value)
  if (!newUrl?.trim()) {
    previewHint.value = ''
    return
  }
  if (newUrl === oldUrl) return
  if (skipNextShareurlAutoLocate.value) {
    skipNextShareurlAutoLocate.value = false
    return
  }

  autoPreviewTimer.value = setTimeout(async () => {
    autoLocateRunId.value += 1
    const runId = autoLocateRunId.value
    previewHint.value = '正在自动定位...'

    try {
      const url = newUrl.trim()

      // Step 1: Use previewShareBatch to get pdir_fid
      const batchRes = await previewShareBatch({ shareurls: [url], account_name: state.account_choice !== '__AUTO__' ? state.account_choice : null })
      if (runId !== autoLocateRunId.value) return

      const row = (batchRes.items || []).find(x => String(x.shareurl || '').trim() === url)
      if (row && row.ok) {
        const fid = String((row as any).pdir_fid || (row as any).resolved_pdir_fid || '').trim()
        // 排除根目录与路径型 fid（如百度的 '/'）：无需/无法重写链接，保持用户输入不变
        if (fid && fid !== '0' && fid !== 'root' && !fid.includes('/')) {
          // Auto deep-in: rewrite shareurl with resolved pdir_fid
          const resolved = getShareurl(url, { fid })
          if (resolved !== url) {
            state.shareurl = resolved
            state.startfid = ''
            // The watch will re-trigger, so return here
            previewHint.value = '已自动定位到实际文件夹'
            return
          }
        }
      }

      // Step 2: Preview share to get file list
      const res = await previewShare(buildPreviewParams())
      if (runId !== autoLocateRunId.value) return

      if (res?.items?.length) {
        previewItems.value = res.items
        previewTotal.value = res.items.length

        // If there's only one directory, try auto-drilling
        const dirs = res.items.filter((i: any) => i.is_dir)
        if (dirs.length === 1 && res.items.length === 1) {
          const deepRes = await previewShare(buildPreviewParams({ pdir_fid: dirs[0].fid }))
          if (runId !== autoLocateRunId.value) return
          if (deepRes?.items?.length) {
            previewItems.value = deepRes.items
            previewTotal.value = deepRes.items.length
            // Rewrite shareurl to deep path
            const deepUrl = getShareurl(state.shareurl.trim(), { fid: dirs[0].fid })
            if (deepUrl !== state.shareurl.trim()) {
              state.shareurl = deepUrl
              previewHint.value = `已自动进入: ${dirs[0].name}`
              return
            }
          }
        }

        // Step 3: Auto-fill task name
        if (!state.taskname && res.items.length > 0) {
          // Use first item name or share name from response
          const firstDir = res.items.find((i: any) => i.is_dir)
          state.taskname = firstDir?.name || res.items[0]?.name || ''
        }

        previewHint.value = `已预览 ${previewTotal.value} 个文件`
      } else {
        previewHint.value = '链接无效或无文件'
      }

      // Step 4: Auto-fill savepath
      if (runId === autoLocateRunId.value) {
        autoFillSavepath(runId).catch(() => {})
      }
    } catch (e: any) {
      if (runId !== autoLocateRunId.value) return
      previewHint.value = '预览失败: ' + (e?.message || '网络错误')
    }
  }, 800)
})

// ===== Preview =====
function buildPreviewParams(overrides: Record<string, any> = {}) {
  const accountName = state.account_choice !== '__AUTO__' ? state.account_choice : undefined
  return {
    shareurl: state.shareurl.trim(),
    account_name: accountName,
    max_items: 200,
    taskname: state.taskname || undefined,
    pattern: state.pattern || undefined,
    replace: state.replace || undefined,
    sort_index: state.sort_index ?? undefined,
    savepath: state.savepath || undefined,
    ignore_extension: state.ignore_extension ?? undefined,
    update_subdir: state.update_subdir || undefined,
    startfid: state.startfid || undefined,
    tmdb_id: state.tmdb_id ?? undefined,
    tmdb_media_type: state.tmdb_media_type || undefined,
    allow_archives: Boolean(state.auto_unarchive_enable),
    ...overrides,
  }
}

async function handlePreview() {
  const url = state.shareurl.trim()
  if (!url) return
  previewError.value = ''
  previewItems.value = []
  previewTotal.value = 0
  // 内容加载与目录导航统一由 SharePreviewDialog 负责
  showPreviewModal.value = true
}

/** 主链接预览首次加载完成：回填任务名与预览计数 */
function onMainPreviewLoaded(items: SharePreviewItem[]) {
  previewItems.value = items
  previewTotal.value = items.length
  if (!state.taskname && items.length > 0) {
    state.taskname = items[0].name || ''
  }
  previewHint.value = items.length ? `已预览 ${items.length} 个文件` : '链接无效或无文件'
}

/** 剥除分享链接上的子目录定位（#/list/share/xxx、fid= 参数），得到分享根链接 */
function stripShareurlSubdir(shareurl: string): string {
  const baseUrl = String(shareurl || '').trim()
  if (!baseUrl) return baseUrl
  try {
    const url = new URL(baseUrl.startsWith('http') ? baseUrl : `https://x.com/${baseUrl}`)
    url.searchParams.delete('fid')
    url.hash = ''
    return baseUrl.startsWith('http') ? url.toString() : `${url.pathname.slice(1)}${url.search}`
  } catch {
    return baseUrl.replace(/#\/list\/share\/[^?]*/g, '').replace(/([?&])fid=[^&]*&?/g, '$1').replace(/[?&]$/, '')
  }
}

/** 预览弹窗“使用当前文件夹”：根目录则剥除子目录定位，否则将 fid 写回 shareurl */
function onPickShareFolder(payload: { root: boolean; pdir_fid?: string; name?: string }) {
  if (payload.root) {
    const baseUrl = state.shareurl.trim()
    const nextShareurl = stripShareurlSubdir(baseUrl)
    if (nextShareurl !== baseUrl) {
      skipNextShareurlAutoLocate.value = true
      state.shareurl = nextShareurl
    }
    state.startfid = ''
    previewHint.value = '已使用分享根目录'
    toast.success('已选择分享根目录')
    showPreviewModal.value = false
    return
  }
  const fid = String(payload.pdir_fid || '').trim()
  if (!fid) return
  state.startfid = ''
  const baseUrl = state.shareurl.trim()
  const nextShareurl = getShareurl(baseUrl, { fid, name: payload.name })
  if (nextShareurl !== baseUrl) {
    skipNextShareurlAutoLocate.value = true
    state.shareurl = nextShareurl
  }
  previewHint.value = `已使用当前文件夹: ${payload.name || ''}`
  toast.success(`已选择当前目录: ${payload.name || ''}`)
  showPreviewModal.value = false
}

// ===== Path Browser =====
async function openPathBrowser() {
  showPathBrowser.value = true
  browsePath.value = state.savepath || '/'
  browseError.value = ''
  await loadBrowseDir(browsePath.value)
}

async function loadBrowseDir(dirPath: string) {
  browseLoading.value = true
  browseError.value = ''
  const accountName = state.account_choice !== '__AUTO__' ? state.account_choice : null
  try {
    const data = await browseDrive({
      dir_path: dirPath,
      account_name: accountName,
      shareurl: state.shareurl || null,
      max_items: 200,
    })
    browsePath.value = data.dir_path || dirPath
    browseItems.value = data.items || []
  } catch (e: any) {
    browseError.value = e?.message || '浏览失败'
    browseItems.value = []
  } finally {
    browseLoading.value = false
  }
}

function enterDir(item: DriveBrowseItem) {
  const newPath = browsePath.value.endsWith('/')
    ? browsePath.value + item.name
    : browsePath.value + '/' + item.name
  loadBrowseDir(newPath)
}

function browseUp() {
  const parts = browsePath.value.replace(/\/+$/, '').split('/')
  parts.pop()
  const parent = parts.join('/') || '/'
  loadBrowseDir(parent)
}

function confirmPath() {
  state.savepath = browsePath.value
  showPathBrowser.value = false
}

function useCurrentPath(withTaskname: boolean) {
  const base = browsePath.value || '/'
  if (withTaskname && state.taskname?.trim()) {
    state.savepath = `${base}/${state.taskname.trim()}`.replace(/\/+/g, '/')
  } else {
    state.savepath = base
  }
  showPathBrowser.value = false
}

// ===== TMDB Search =====
let tmdbSearchTimer: ReturnType<typeof setTimeout> | null = null

function openTmdbSearch() {
  showTmdbSearch.value = !showTmdbSearch.value
  if (showTmdbSearch.value) {
    tmdbQuery.value = state.taskname || ''
    tmdbResults.value = []
    tmdbSearchConfigured.value = true
    if (tmdbQuery.value.trim()) {
      doTmdbSearch().catch(() => {})
    }
  }
}

// Watch tmdbQuery with debounce for auto-search
watch(tmdbQuery, (val) => {
  if (!showTmdbSearch.value) return
  if (tmdbSearchTimer) clearTimeout(tmdbSearchTimer)
  if (!val.trim()) return
  tmdbSearchTimer = setTimeout(() => doTmdbSearch(), 500)
})

async function doTmdbSearch() {
  const q = tmdbQuery.value.trim()
  if (!q) return
  tmdbSearching.value = true
  tmdbResults.value = []
  try {
    const data = await searchTMDB({ q, type: 'multi' })
    tmdbSearchConfigured.value = Boolean(data.configured)
    tmdbResults.value = data.items || []
  } catch (e: any) {
    toast.error(e?.message || 'TMDB搜索失败')
  } finally {
    tmdbSearching.value = false
  }
}

async function selectTmdb(item: TMDBBrief) {
  state.tmdb_id = item.id || null
  state.tmdb_media_type = (item.media_type as 'tv' | 'movie') || state.tmdb_media_type
  if (!state.taskname) {
    state.taskname = item.title || item.name || ''
  }
  await applyAutoRunweekFromTmdb(Number(item.id) || 0, state.tmdb_media_type)
  showTmdbSearch.value = false
  toast.success(`已关联: ${item.title || item.name} (${item.id})`)
  // 绑定 TMDB 后立即根据选择的网盘/链接和分类规则自动填充保存路径
  triggerAutoFillSavepath(false)
}

function clearTmdbSelection() {
  state.tmdb_id = null
  state.runweek_mode = 'manual'
  state.runweek = []
  tmdbResults.value = []
  showTmdbSearch.value = false
  toast.success('已清除 TMDB 关联')
}

// ===== StartFID Picker =====
async function openStartfidPicker() {
  if (!state.shareurl.trim()) {
    toast.error('请先填写分享链接')
    return
  }
  showStartfidPicker.value = true
  startfidLoading.value = true
  startfidError.value = ''
  startfidItems.value = []
  try {
    const data = await previewShare(buildPreviewParams({ max_items: 500, startfid: null }))
    // Filter non-dir files and sort by date descending (newest first)
    const files = (data.items || []).filter((item) => !item.is_dir)
    files.sort((a, b) => {
      const ta = parseServerDate(a.updated_at)?.getTime() ?? 0
      const tb = parseServerDate(b.updated_at)?.getTime() ?? 0
      return tb - ta
    })
    startfidItems.value = files
  } catch (e: any) {
    startfidError.value = e?.message || '获取文件列表失败'
  } finally {
    startfidLoading.value = false
  }
}

function selectStartfid(item: SharePreviewItem) {
  state.startfid = item.fid
  showStartfidPicker.value = false
  toast.success(`已选择起始文件: ${item.name}`)
}

// ===== Weekday =====
function toggleWeekday(day: number) {
  const idx = state.runweek.indexOf(day)
  if (idx === -1) {
    state.runweek.push(day)
    state.runweek.sort((a, b) => a - b)
  } else {
    state.runweek.splice(idx, 1)
  }
}

// ===== Sync Task Reorder (Drag & Arrow) =====
const syncDragIndex = ref<number | null>(null)

function moveSyncTask(index: number, direction: -1 | 1) {
  const target = index + direction
  if (target < 0 || target >= state.sync_task_uids.length) return
  const arr = [...state.sync_task_uids]
  const [item] = arr.splice(index, 1)
  arr.splice(target, 0, item)
  state.sync_task_uids = arr
}

function onSyncDragStart(index: number, event: DragEvent) {
  syncDragIndex.value = index
  if (event.dataTransfer) {
    event.dataTransfer.effectAllowed = 'move'
  }
}

function onSyncDragOver(_index: number, event: DragEvent) {
  if (event.dataTransfer) {
    event.dataTransfer.dropEffect = 'move'
  }
}

function onSyncDrop(targetIndex: number) {
  const fromIndex = syncDragIndex.value
  if (fromIndex === null || fromIndex === targetIndex) return
  const arr = [...state.sync_task_uids]
  const [item] = arr.splice(fromIndex, 1)
  arr.splice(targetIndex, 0, item)
  state.sync_task_uids = arr
  syncDragIndex.value = null
}

function onSyncDragEnd() {
  syncDragIndex.value = null
}

// ===== Build Payload =====
function buildPayload() {
  const accountName = state.account_choice !== '__AUTO__' ? state.account_choice : null
  const shareurlTrim = state.shareurl.trim()
  const effectiveAutoSearch = Boolean(state.auto_search_enabled) || !shareurlTrim
  const extra: Record<string, any> = {
    runweek_mode: state.runweek_mode,
    runweek: state.runweek_mode === 'auto' ? [] : [...state.runweek],
    update_subdir_resave_mode: state.update_subdir_resave_mode,
    auto_update_115_shareurl: Boolean(state.auto_update_115_shareurl),
    dedup_library_episodes: Boolean(state.dedup_library_episodes),
    auto_delete_on_complete: Boolean(state.auto_delete_on_complete),
    ai_fallback_enabled: Boolean(state.ai_fallback_enabled),
    auto_unzip: Boolean(state.auto_unarchive_enable),
    auto_unzip_clean: Boolean(state.auto_unarchive_clean),
    auto_unzip_clean_dir: Boolean(state.auto_unarchive_clean_zipdir),
    ...(state.preferred_accounts.length ? { preferred_accounts: [...state.preferred_accounts] } : {}),
    ...(state.variety_episode_mode ? { variety_episode_mode: state.variety_episode_mode } : {}),
    ...(state.variety_extra_policy ? { variety_extra_policy: state.variety_extra_policy } : {}),
    ...(state.only_after_episode && Number(state.only_after_episode) > 0
      ? { only_after_episode: Number(state.only_after_episode) }
      : {}),
    auto_search: {
      enabled: effectiveAutoSearch,
      keep_manual: Boolean(state.auto_search_keep_manual),
      trigger: state.auto_search_trigger,
      min_interval_minutes: Number(state.auto_search_min_interval_minutes),
    },
  }
  return {
    task_type: 'drama',
    taskname: state.taskname.trim() || '未命名任务',
    shareurl: shareurlTrim,
    shareurls: [shareurlTrim, ...backupLinks.value.map((x) => x.url)].filter(Boolean),
    savepath: state.savepath.trim(),
    sync_task_uids: [...state.sync_task_uids],
    pattern: state.pattern.trim() || null,
    replace: state.replace.trim() || null,
    enddate: state.enddate.trim() || null,
    ignore_extension: state.ignore_extension,
    sort_index: state.sort_index,
    startfid: state.startfid.trim() || null,
    account_name: accountName,
    update_subdir: state.update_subdir.trim() || null,
    tmdb_id: state.tmdb_id,
    tmdb_media_type: state.tmdb_id ? state.tmdb_media_type : null,
    enabled: state.enabled,
    addition: {
      ...state.addition,
      auto_unarchive: {
        enable: Boolean(state.auto_unarchive_enable),
        auto_clean: Boolean(state.auto_unarchive_clean),
        auto_clean_zipdir: Boolean(state.auto_unarchive_clean_zipdir),
      },
    },
    extra,
  }
}

// ===== Submit =====
async function handleSubmit() {
  const hasUrl = Boolean(state.shareurl.trim())
  if (!hasUrl && !state.taskname.trim() && !state.tmdb_id) {
    toast.error('未填写分享链接时，请至少填写任务名称或关联 TMDB')
    return
  }
  if (!state.savepath.trim()) {
    toast.error('请填写保存路径')
    return
  }
  if (!hasUrl) {
    state.auto_search_enabled = true
  }

  const payload = buildPayload()
  submitting.value = true
  try {
    if (isEditing.value && props.editTask) {
      await updateMutation.mutateAsync({ taskId: props.editTask.id, payload })
      if (state.auto_delete_on_complete && props.editTask.subscription_completed) {
        toast.success('保存成功（该订阅已完成，点击卡片「运行」或顶部「停止已完结」即可触发自动删除）')
      } else {
        toast.success('保存成功')
      }
    } else {
      await createMutation.mutateAsync(payload)
      toast.success(hasUrl ? '保存成功' : '已创建零链接追剧任务，后台正在自动搜源回填链接')
    }
    resetAndClose()
  } catch (e: any) {
    toast.error(extractErrorMessage(e, '保存失败'))
  } finally {
    submitting.value = false
  }
}

// ===== Run Once =====
function handleRunOnce() {
  if (!state.shareurl.trim() && !state.taskname.trim()) {
    toast.error('请填写分享链接或任务名称')
    return
  }
  if (!state.savepath.trim()) {
    toast.error('请填写保存路径')
    return
  }
  const payload: Record<string, any> = buildPayload()
  payload.extra = {
    ...(payload.extra || {}),
    allow_once: true,
    runweek: [],
  }
  // 编辑已存在任务时带上 task_uid，后端据此关联真实任务：
  // 失败时才能写入 shareurl_ban 并触发自动修复，成功时才能触发115自动换链
  const editingUid = String(props.editTask?.task_uid || '').trim()
  if (editingUid) payload.task_uid = editingUid
  emit('run-once', payload)
}

/** 预览弹窗「仅转存选中 (N)」：一次性按勾选 fid 执行转存，不写入任务持久化配置 */
function onPreviewTransferSelected(sel: SharePreviewTransferSelectedPayload, closeTarget: 'main' | 'backup') {
  if (!sel.fids.length) return
  if (!state.savepath.trim()) {
    toast.error('请先填写保存路径后再转存选中文件')
    return
  }
  const rawBaseUrl = String(sel.shareurl || state.shareurl || '').trim()
  const baseUrl = sel.passcode ? mergeShareurlPasscode(rawBaseUrl, sel.passcode) : rawBaseUrl
  if (!baseUrl) {
    toast.error('缺少有效的分享链接')
    return
  }
  const targetShareurl = sel.root
    ? stripShareurlSubdir(baseUrl)
    : (String(sel.pdir_fid || '').trim()
        ? getShareurl(baseUrl, { fid: String(sel.pdir_fid), name: sel.dir_name })
        : baseUrl)

  const payload: Record<string, any> = buildPayload()
  payload.shareurl = targetShareurl
  payload.shareurls = [targetShareurl]
  payload.extra = {
    ...(payload.extra || {}),
    allow_once: true,
    runweek: [],
    selected_fids: [...sel.fids],
  }
  const editingUid = String(props.editTask?.task_uid || '').trim()
  if (editingUid) payload.task_uid = editingUid

  if (closeTarget === 'backup') {
    backupPreviewVisible.value = false
  } else {
    showPreviewModal.value = false
  }
  toast.info(`正在仅转存已勾选的 ${sel.fids.length} 个文件…`)
  emit('run-once', payload)
}

/** 预览弹窗「从第 X 集起追」：自动填充 only_after_episode = X - 1 */
function onPreviewSetOnlyAfter(payload: { only_after_episode: number; start_episode: number }) {
  state.only_after_episode = payload.only_after_episode
  toast.success(`已设为「仅转存第 ${payload.only_after_episode} 集之后」（即从第 ${payload.start_episode} 集起追），保存任务后生效`)
}

const lastSubModalClosedAt = ref(0)
watch(showResourceSearch, (val, prev) => {
  if (prev && !val) lastSubModalClosedAt.value = Date.now()
})

function handleOverlayClick() {
  // 子弹窗开启中或刚关闭的 350ms 保护期内，禁止点击遮罩穿透关闭主表单，避免丢失未保存内容
  if (showResourceSearch.value || backupPreviewVisible.value || showPathBrowser.value || showTmdbSearch.value || showPreviewModal.value) {
    return
  }
  if (Date.now() - lastSubModalClosedAt.value < 350) {
    return
  }
  // 已有未保存的新建/修改内容时，阻止误触空白处直接丢失表单，引导点右上角 × 或「取消」
  if (!isEditing.value && (state.taskname.trim() || state.shareurl.trim() || state.auto_search_enabled)) {
    toast.info('表单尚未保存，如需放弃请点击右上角 × 或左下角「取消」')
    return
  }
  resetAndClose()
}

function resetAndClose() {
  resetForm()
  previewItems.value = []
  previewError.value = ''
  emit('close')
}

// ===== Resource Search Dialog =====
// 已指定账号 → 该账号网盘类型；自动+已填分享链接 → 链接推断类型；均无则不限定单一类型
const resourceSearchDriveType = computed(() => {
  if (state.account_choice !== '__AUTO__') {
    const acc = (accountsData.value || []).find(a => String(a.name) === state.account_choice)
    const dt = String(acc?.drive_type || '').trim()
    if (dt) return dt
  }
  const byUrl = detectDriveTypeByUrl(state.shareurl)
  return byUrl ? String(byUrl) : null
})

// 新增任务且未确定类型时，按已有可用账号类型限定搜索范围
const resourceSearchDriveTypes = computed(() => {
  const out: string[] = []
  for (const a of accountsData.value || []) {
    if (a.enabled === false) continue
    const status = String((a as any).runtime_status || '').trim()
    if (status && status !== 'active') continue
    const dt = String(a.drive_type || '').trim()
    if (dt && !out.includes(dt)) out.push(dt)
  }
  return out
})

function openResourceSearch() {
  if (resourceSearchOpening.value) return
  resourceSearchOrigin.value = 'main'
  resourceSearchOpening.value = true
  ;(async () => {
    let q = String(state.taskname || '').trim()
    // 已关联 TMDB 时优先用 TMDB 标题作为搜索词（任务名可能带季/画质等噪声）
    if (Number(state.tmdb_id) > 0) {
      const detail = await getTmdbDetailForCurrent()
      const title = String(detail?.name || detail?.title || '').trim()
      if (title) q = title
    }
    resourceSearchQuery.value = q
    showResourceSearch.value = true
  })().finally(() => {
    resourceSearchOpening.value = false
  })
}

function onResourceSelected(item: TaskSuggestionItem) {
  state.shareurl = item.shareurl // 填充分享链接，会触发自动定位
  if (!state.taskname?.trim() && item.taskname) state.taskname = item.taskname
}

/** 多选搜索动作：替换主链接 / 追加备用 / 替换指定备用链接 */
function onResourceAction(key: string, items: TaskSuggestionItem[]) {
  const urls = items.map((x) => String(x.shareurl || '').trim()).filter(Boolean)
  if (!urls.length) return
  if (key === 'replace_main') {
    const first = items[0]
    const url = urls[0]
    // 旧主链接降为备用（同盘时），避免直接丢弃已配置链接
    const oldMain = String(state.shareurl || '').trim()
    if (/[?&#]fid=/i.test(url) || /#\/list\/share\//i.test(url)) {
      skipNextShareurlAutoLocate.value = true
    }
    state.shareurl = url
    // 换主链接后原链接内的起始文件已失效
    state.startfid = ''
    mainLinkStatus.value = 'unknown'
    mainLinkReason.value = null
    if (oldMain && oldMain !== url && detectDriveTypeByUrl(oldMain) === detectDriveTypeByUrl(url)) {
      const kept = backupLinks.value.filter((x) => x.url !== oldMain && x.url !== url)
      // 旧主链接降为备用时也遵守上限，超限则丢弃最后一条
      backupLinks.value = [
        { url: oldMain, status: 'unknown', reason: null, last_checked_at: null },
        ...kept,
      ].slice(0, MAX_BACKUP_LINKS)
    } else {
      backupLinks.value = backupLinks.value.filter((x) => x.url !== url && isSameDriveAsMain(x.url))
    }
    if (!state.taskname?.trim() && first?.taskname) state.taskname = first.taskname
    toast.success('已替换主链接')
    return
  }
  if (key === 'append_backup') {
    if (!state.shareurl.trim()) {
      // 无主链接时首条作为主链接，其余作备用
      state.shareurl = urls[0]
      mainLinkStatus.value = 'unknown'
      mainLinkReason.value = null
      appendBackupLinks(urls.slice(1))
      return
    }
    appendBackupLinks(urls)
    return
  }
  if (key === 'replace_one') {
    const origin = resourceSearchOrigin.value
    const index = origin.startsWith('replace:') ? Number(origin.split(':')[1]) : -1
    const url = urls[0]
    if (index < 0 || index >= backupLinks.value.length) return
    if (!isSameDriveAsMain(url)) {
      toast.error('备用链接必须与主链接同网盘类型')
      return
    }
    const used = usedLinkSet()
    used.delete(backupLinks.value[index].url)
    if (used.has(url)) {
      toast.error('该链接已存在')
      return
    }
    backupLinks.value[index] = { url, status: 'unknown', reason: null, last_checked_at: null }
    locateBackupLink(backupLinks.value[index]).catch(() => {})
    toast.success('已替换备用链接')
  }
}

/** 备用区“搜索添加”/行“换链”入口 */
function openResourceSearchForBackup(origin: 'backup' | `replace:${number}`) {
  resourceSearchOrigin.value = origin
  resourceSearchQuery.value = String(state.taskname || '').trim()
  showResourceSearch.value = true
}

// ===== Helpers =====
function getTmdbTitle(item: TMDBBrief): string {
  return item.title || item.name || item.original_title || item.original_name || ''
}
function getTmdbYear(item: TMDBBrief): string {
  const d = item.release_date || item.first_air_date
  return d ? d.slice(0, 4) : ''
}
function getTmdbPoster(item: TMDBBrief): string {
  return item.poster_path ? `https://image.tmdb.org/t/p/w92${item.poster_path}` : ''
}
</script>

<template>
  <!-- ===== 主链接预览（可选目录 + 可勾选文件按选转存）：复用通用预览组件 ===== -->
  <SharePreviewDialog
    v-model:visible="showPreviewModal"
    :shareurl="state.shareurl"
    :readonly="false"
    :selectable-files="true"
    :preview-context="sharePreviewContext"
    @loaded="onMainPreviewLoaded"
    @passcode-applied="onMainPasscodeApplied"
    @pick-folder="onPickShareFolder"
    @transfer-selected="onPreviewTransferSelected($event, 'main')"
    @set-only-after="onPreviewSetOnlyAfter"
  />

  <!-- ===== StartFID Picker Modal ===== -->
  <Teleport to="body">
    <div v-if="showStartfidPicker" class="fixed inset-0 z-[100] flex items-center justify-center">
      <div class="absolute inset-0 bg-black/60" @click="showStartfidPicker = false" />
      <div class="modal-surface relative z-10 flex max-h-[70vh] w-[560px] flex-col overflow-hidden">
        <div class="modal-bar flex items-center justify-between border-b border-[hsl(var(--border))] px-5 py-3">
          <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">选择起始文件</h3>
          <button class="icon-action" @click="showStartfidPicker = false">
            <X class="h-4 w-4 text-[hsl(var(--muted-foreground))]" />
          </button>
        </div>
        <div class="px-5 py-2 border-b border-[hsl(var(--border))]">
          <p class="text-xs text-[hsl(var(--muted-foreground))]">选择一个文件作为转存起始点，排在此文件之前的文件将被跳过（按日期从新到旧排序）</p>
        </div>
        <!-- Table Header -->
        <div class="grid grid-cols-[1fr_70px_110px] gap-2 px-5 py-2 border-b border-[hsl(var(--border))] text-xs font-medium text-[hsl(var(--muted-foreground))]">
          <span>文件名</span><span>大小</span><span>日期</span>
        </div>
        <div class="flex-1 overflow-y-auto px-5 py-3">
          <div v-if="startfidLoading" class="flex items-center justify-center py-8">
            <Loader2 class="h-5 w-5 animate-spin text-[hsl(var(--muted-foreground))]" />
          </div>
          <div v-else-if="startfidError" class="text-xs text-red-500 py-4 text-center">{{ startfidError }}</div>
          <div v-else-if="startfidItems.length === 0" class="text-xs text-[hsl(var(--muted-foreground))] py-4 text-center">无文件可选</div>
          <div v-else class="space-y-0.5">
            <div
              v-for="item in startfidItems"
              :key="item.fid"
              class="grid grid-cols-[1fr_70px_110px] gap-2 items-center px-3 py-2 rounded cursor-pointer hover:bg-[hsl(var(--accent))] text-sm"
              :class="state.startfid === item.fid ? 'bg-[hsl(var(--accent))] ring-1 ring-[hsl(var(--primary))]' : ''"
              @click="selectStartfid(item)"
            >
              <div class="flex items-center gap-2 min-w-0">
                <FileText class="h-4 w-4 text-[hsl(var(--muted-foreground))] shrink-0" />
                <span class="truncate text-[hsl(var(--foreground))]">{{ item.name }}</span>
              </div>
              <span class="text-[hsl(var(--muted-foreground))] text-xs">{{ item.size ? formatSize(item.size) : '-' }}</span>
              <span class="text-[hsl(var(--muted-foreground))] text-xs">{{ formatTime(item.updated_at) }}</span>
            </div>
          </div>
        </div>
        <div class="modal-bar flex items-center justify-between border-t border-[hsl(var(--border))] px-5 py-3">
          <Button v-if="state.startfid" size="sm" variant="outline" class="rounded-full" @click="state.startfid = ''; showStartfidPicker = false">
            清除选择
          </Button>
          <div v-else />
          <Button size="sm" variant="outline" class="rounded-full" @click="showStartfidPicker = false">
            关闭
          </Button>
        </div>
      </div>
    </div>
  </Teleport>

  <!-- ===== Path Browser Modal ===== -->
  <Teleport to="body">
    <div v-if="showPathBrowser" class="fixed inset-0 z-[100] flex items-center justify-center">
      <div class="absolute inset-0 bg-black/50" @click="showPathBrowser = false" />
      <div class="modal-surface relative z-10 flex max-h-[80vh] w-[600px] flex-col overflow-hidden">
        <div class="modal-bar flex items-center justify-between border-b border-[hsl(var(--border))] px-5 py-3">
          <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">浏览保存路径</h3>
          <button class="icon-action" @click="showPathBrowser = false">
            <X class="h-4 w-4 text-[hsl(var(--muted-foreground))]" />
          </button>
        </div>
        <div class="px-5 py-3 border-b border-[hsl(var(--border))] flex items-center justify-between">
          <span class="text-xs text-[hsl(var(--muted-foreground))] truncate max-w-[360px]">当前: {{ browsePath }}</span>
          <button class="text-xs text-[hsl(var(--primary))] hover:underline flex items-center gap-1 shrink-0" @click="browseUp">
            <ArrowUp class="h-3 w-3" /> 返回上级
          </button>
        </div>
        <div class="flex-1 overflow-y-auto px-5 py-3">
          <div v-if="browseLoading" class="flex items-center justify-center py-8">
            <Loader2 class="h-5 w-5 animate-spin text-[hsl(var(--muted-foreground))]" />
          </div>
          <div v-else-if="browseError" class="text-xs text-red-500 py-4 text-center">{{ browseError }}</div>
          <div v-else-if="browseItems.length === 0" class="text-xs text-[hsl(var(--muted-foreground))] py-4 text-center">无文件或目录</div>
          <div v-else class="space-y-0.5">
            <div
              v-for="item in browseItems"
              :key="item.fid"
              class="flex items-center gap-2 px-2 py-2 rounded text-sm"
              :class="item.is_dir ? 'cursor-pointer hover:bg-[hsl(var(--accent))]' : 'opacity-80'"
              @click="item.is_dir && enterDir(item)"
            >
              <component
                :is="item.is_dir ? Folder : FileText"
                class="h-4 w-4 text-[hsl(var(--muted-foreground))] shrink-0"
              />
              <span class="truncate text-[hsl(var(--foreground))] flex-1 min-w-0">{{ item.file_name || item.name }}</span>
              <span class="shrink-0 text-[10px] text-[hsl(var(--muted-foreground))]">
                {{ item.is_dir ? `${item.include_items || 0}项` : formatSize(item.size || 0) || '-' }}
              </span>
            </div>
          </div>
        </div>
        <div class="modal-bar flex gap-2 border-t border-[hsl(var(--border))] px-5 py-3">
          <Button size="sm" class="rounded-full" @click="useCurrentPath(false)">使用当前文件夹</Button>
          <Button v-if="state.taskname?.trim()" size="sm" variant="outline" class="rounded-full" @click="useCurrentPath(true)">
            当前文件夹/{{ state.taskname.trim() }}
          </Button>
          <div class="flex-1" />
          <Button size="sm" class="rounded-full" @click="confirmPath">确认选择此路径</Button>
        </div>
      </div>
    </div>
  </Teleport>

  <!-- ===== Main Sheet ===== -->
  <Teleport to="body">
    <Transition name="sheet-right">
      <div v-if="props.open" class="fixed inset-0 z-50 flex justify-end">
        <!-- Overlay -->
        <div class="absolute inset-0 bg-black/50 transition-opacity" @mousedown.self="handleOverlayClick" />
        <!-- Panel -->
        <div class="relative z-10 flex h-full w-full max-w-lg flex-col border-l border-[hsl(var(--border))] bg-[hsl(var(--card))] shadow-2xl">
          <!-- Header -->
          <div class="modal-bar flex items-center justify-between border-b border-[hsl(var(--border))] px-6 py-4">
            <h2 class="text-lg font-semibold tracking-tight text-[hsl(var(--foreground))]">{{ title }}</h2>
            <button class="icon-action" @click="resetAndClose">
              <X class="h-5 w-5" />
            </button>
          </div>

          <!-- Scrollable Form -->
          <div class="flex-1 overflow-y-auto px-6 py-5 space-y-6">
            <!-- ===== 基础信息 ===== -->
            <section class="space-y-4">
              <h3 class="section-heading">
                基础信息
              </h3>
              
              <!-- 任务名称 -->
              <div>
                <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">任务名称</label>
                <div class="relative">
                  <Input v-model="state.taskname" placeholder="可选，默认从预览自动提取" class="pr-24" />
                  <Button
                    size="sm" variant="ghost"
                    class="absolute right-1 top-1/2 -translate-y-1/2 h-7 text-xs"
                    :disabled="resourceSearchOpening"
                    @click="openResourceSearch">
                    <Loader2 v-if="resourceSearchOpening" class="h-3 w-3 mr-1 animate-spin" />
                    <Search v-else class="h-3 w-3 mr-1" />
                    搜索资源
                  </Button>
                </div>
              </div>

              <!-- F-064: 显眼三选一资源来源引导条 -->
              <div class="grid grid-cols-3 gap-2">
                <button
                  type="button"
                  class="rounded-xl border border-[hsl(var(--primary)/0.35)] bg-[hsl(var(--primary)/0.07)] px-2.5 py-2 text-left transition-colors hover:bg-[hsl(var(--primary)/0.14)] cursor-pointer"
                  :disabled="resourceSearchOpening"
                  @click="openResourceSearch"
                >
                  <div class="text-xs font-semibold text-[hsl(var(--primary))]">从资源源搜索</div>
                  <div class="mt-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">CloudSaver / PanSou</div>
                </button>
                <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] px-2.5 py-2">
                  <div class="text-xs font-semibold text-[hsl(var(--foreground))]">粘贴分享链接</div>
                  <div class="mt-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">支持夸克/115/天翼等</div>
                </div>
                <button
                  type="button"
                  class="rounded-xl border px-2.5 py-2 text-left transition-colors cursor-pointer"
                  :class="state.auto_search_enabled ? 'border-emerald-500/45 bg-emerald-500/10' : 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.2)] hover:bg-[hsl(var(--accent))]'"
                  @click="state.auto_search_enabled = !state.auto_search_enabled"
                >
                  <div class="text-xs font-semibold" :class="state.auto_search_enabled ? 'text-emerald-600 dark:text-emerald-400' : 'text-[hsl(var(--foreground))]'">
                    {{ state.auto_search_enabled ? '已开自动搜源' : '开启自动搜源' }}
                  </div>
                  <div class="mt-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">全网盘定期自动追更</div>
                </button>
              </div>

              <!-- 分享链接 (F-073: 允许留空创建零链接追剧任务) -->
              <div>
                <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">
                  分享链接
                  <span class="ml-1 text-xs font-normal text-[hsl(var(--muted-foreground))]">（可选，留空将自动搜源回填）</span>
                  <span v-if="state.shareurl.trim() && mainLinkStatus !== 'unknown'" class="ml-1.5 rounded-full border px-1.5 py-0.5 text-[10px] font-normal" :class="statusClass(mainLinkStatus)" :title="mainLinkReason || ''">
                    {{ statusLabel(mainLinkStatus) }}
                  </span>
                </label>
                <div class="flex gap-2">
                  <Input v-model="state.shareurl" placeholder="粘贴分享链接，或留空自动搜源..." class="flex-1" />
                  <Button variant="outline" size="sm" :disabled="!state.shareurl.trim() || previewing" @click="handlePreview">
                    <Loader2 v-if="previewing" class="h-4 w-4 animate-spin" />
                    <Eye v-else class="h-4 w-4" />
                  </Button>
                </div>
                <p v-if="!state.shareurl.trim()" class="mt-1.5 rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-2.5 py-1.5 text-[11px] text-emerald-700 dark:text-emerald-300">
                  零链接模式：只填任务名称与保存路径即可保存，系统会自动开启全网盘搜源并在后台异步回填分享链接。
                </p>
              </div>

              <!-- 备用分享链接：主链接失效时自动切换 -->
              <div class="rounded-md border border-[hsl(var(--border))] px-3 py-2">
                <div class="flex items-center justify-between gap-2">
                  <button class="flex items-center gap-1 text-sm font-medium text-[hsl(var(--foreground))]" @click="backupOpen = !backupOpen">
                    <component :is="backupOpen ? ChevronUp : ChevronDown" class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
                    多源链接
                    <span v-if="backupLinks.length" class="rounded-full border border-[hsl(var(--primary))] px-1.5 text-[10px] text-[hsl(var(--primary))]">{{ backupLinks.length }}/{{ MAX_BACKUP_LINKS }}</span>
                  </button>
                  <div class="flex items-center gap-1">
                    <Button size="sm" variant="ghost" class="h-7 text-xs" :disabled="!state.shareurl.trim() || backupChecking" @click="checkAllShareLinks">
                      <Loader2 v-if="backupChecking" class="mr-1 h-3 w-3 animate-spin" />
                      验证全部
                    </Button>
                    <Button size="sm" variant="ghost" class="h-7 text-xs" :disabled="backupLinks.length >= MAX_BACKUP_LINKS" @click="openResourceSearchForBackup('backup')">
                      <Search class="mr-1 h-3 w-3" /> 搜索添加
                    </Button>
                  </div>
                </div>
                <div v-if="backupOpen" class="mt-2 space-y-2">
                  <p class="text-xs text-[hsl(var(--muted-foreground))]">每次运行按下表顺序依次对全部链接做一次转存，哪条内容先更新就先被转存。<span class="text-[hsl(var(--foreground))]">顺序 = 转存优先级</span>：同一集多源都有时，靠前的源先转存，靠后的因去重自动跳过（把画质/命名更好的源放在前面）。已标失效的链接不再请求；需与主链接同网盘类型；添加时自动定位一次</p>
                  <div v-if="!backupLinks.length" class="py-1 text-xs text-[hsl(var(--muted-foreground))]">暂无其它源链接</div>
                  <div
                    v-for="(row, idx) in backupLinks"
                    :key="idx"
                    class="flex items-center gap-1.5 rounded border border-[hsl(var(--border))] px-2 py-1.5"
                  >
                    <span class="w-4 shrink-0 text-center text-[10px] text-[hsl(var(--muted-foreground))]" :title="`转存优先级 ${idx + 2}（主链接为 1）`">{{ idx + 2 }}</span>
                    <Input
                      v-model="row.url"
                      class="h-7 min-w-0 flex-1 text-xs"
                      placeholder="分享链接"
                      :title="row.url"
                      @focus="backupEditSnapshot = row.url"
                      @change="onBackupUrlEdited(idx, backupEditSnapshot)"
                      @keydown.enter.prevent="onBackupUrlEdited(idx, backupEditSnapshot)"
                    />
                    <span v-if="row.locating" class="inline-flex shrink-0 items-center gap-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
                      <Loader2 class="h-3 w-3 animate-spin" /> 定位中
                    </span>
                    <span v-else class="shrink-0 rounded-full border px-1.5 text-[10px]" :class="statusClass(row.status)" :title="row.reason || ''">{{ statusLabel(row.status) }}</span>
                    <button class="icon-action h-6 w-6 shrink-0" title="上移（提高转存优先级）" :disabled="idx === 0" @click="moveBackupLink(idx, -1)">
                      <ArrowUp class="h-3 w-3" />
                    </button>
                    <button class="icon-action h-6 w-6 shrink-0" title="下移（降低转存优先级）" :disabled="idx === backupLinks.length - 1" @click="moveBackupLink(idx, 1)">
                      <ArrowDown class="h-3 w-3" />
                    </button>
                    <button class="icon-action h-6 w-6 shrink-0" title="自动定位文件夹" :disabled="row.locating" @click="locateBackupLink(row)">
                      <Folder class="h-3 w-3" />
                    </button>
                    <button class="icon-action h-6 w-6 shrink-0" title="预览内容（可选目录）" @click="openBackupPreview(row)">
                      <Eye class="h-3 w-3" />
                    </button>
                    <button class="icon-action h-6 w-6 shrink-0" title="搜索换链" @click="openResourceSearchForBackup(`replace:${idx}`)">
                      <Search class="h-3 w-3" />
                    </button>
                    <button class="icon-action h-6 w-6 shrink-0" :title="isEditing ? '设为主链接（优先级提到第 1；已保存的链接立即生效）' : '设为主链接（优先级提到第 1）'" :disabled="promotingIndex === idx" @click="promoteBackupLink(idx)">
                      <Loader2 v-if="promotingIndex === idx" class="h-3 w-3 animate-spin" />
                      <Check v-else class="h-3 w-3" />
                    </button>
                    <button class="icon-action h-6 w-6 shrink-0" title="删除" @click="removeBackupLink(idx)">
                      <X class="h-3 w-3" />
                    </button>
                  </div>
                  <div class="flex gap-2">
                    <Input v-model="backupInput" placeholder="手动粘贴分享链接..." class="flex-1 text-xs" :disabled="backupLinks.length >= MAX_BACKUP_LINKS" @keydown.enter.prevent="addBackupFromInput" />
                    <Button size="sm" variant="outline" :disabled="!backupInput.trim() || backupLinks.length >= MAX_BACKUP_LINKS" @click="addBackupFromInput">添加</Button>
                  </div>
                </div>
              </div>

              <!-- 预览错误 -->
              <div v-if="previewError" class="rounded-md bg-red-50 p-3 text-sm text-red-600 dark:bg-red-950/30 dark:text-red-400">
                {{ previewError }}
              </div>
              <!-- 预览提示（自动预览 / 手动预览） -->
              <div v-if="previewHint || previewItems.length > 0" class="flex items-center gap-2">
                <p class="text-xs text-[hsl(var(--muted-foreground))]">
                  {{ previewHint || `已预览 ${previewTotal} 个文件` }}
                </p>
                <button class="text-xs text-[hsl(var(--primary))] hover:underline" @click="showPreviewModal = true">
                  查看详情
                </button>
              </div>

              <!-- 账号选择 + 多网盘优先级队列 -->
              <div class="space-y-2">
                <label class="block text-sm font-medium text-[hsl(var(--foreground))]">账号选择</label>
                <select
                  v-model="state.account_choice"
                  class="field-input"
                >
                  <option value="__AUTO__">自动选择（按分享链接或下方优先队列匹配）</option>
                  <option v-for="acc in activeAccounts" :key="acc.name" :value="acc.name">
                    {{ acc.name }}（{{ acc.drive_type }}）
                  </option>
                </select>
                <!-- 多网盘优先队列（自动搜源 / 跨网盘落盘按顺序选盘） -->
                <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.22)] p-2.5 space-y-2">
                  <div class="flex flex-wrap items-center justify-between gap-2">
                    <span class="text-xs font-medium text-[hsl(var(--foreground))]">
                      多网盘优先队列（可选）
                    </span>
                    <div v-if="availablePreferredAccounts.length > 0" class="flex items-center gap-1.5">
                      <select
                        v-model="preferredAccountPicker"
                        class="h-7 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
                        @change="addPreferredAccount()"
                      >
                        <option value="">+ 添加优先账号...</option>
                        <option v-for="acc in availablePreferredAccounts" :key="acc.name" :value="acc.name">
                          {{ acc.name }}（{{ acc.drive_type }}）
                        </option>
                      </select>
                    </div>
                  </div>
                  <div v-if="state.preferred_accounts.length > 0" class="space-y-1.5">
                    <div
                      v-for="(accName, idx) in state.preferred_accounts"
                      :key="accName"
                      class="flex items-center justify-between gap-2 rounded-lg border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--background))] px-2.5 py-1.5 text-xs"
                    >
                      <div class="flex min-w-0 items-center gap-2">
                        <span class="inline-flex h-5 min-w-5 items-center justify-center rounded-full bg-[hsl(var(--primary)/0.14)] px-1.5 text-[10px] font-semibold text-[hsl(var(--primary))]">
                          #{{ idx + 1 }}
                        </span>
                        <span class="truncate font-medium text-[hsl(var(--foreground))]">{{ accName }}</span>
                        <span v-if="accountDriveType(accName)" class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
                          {{ accountDriveType(accName) }}
                        </span>
                      </div>
                      <div class="flex shrink-0 items-center gap-0.5">
                        <button
                          type="button"
                          class="rounded p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] disabled:opacity-35 cursor-pointer"
                          :disabled="idx === 0"
                          title="上移优先级"
                          @click="movePreferredAccount(idx, -1)"
                        >
                          <ArrowUp class="h-3 w-3" />
                        </button>
                        <button
                          type="button"
                          class="rounded p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] disabled:opacity-35 cursor-pointer"
                          :disabled="idx === state.preferred_accounts.length - 1"
                          title="下移优先级"
                          @click="movePreferredAccount(idx, 1)"
                        >
                          <ArrowDown class="h-3 w-3" />
                        </button>
                        <button
                          type="button"
                          class="rounded p-1 text-[hsl(var(--muted-foreground))] hover:bg-red-500/15 hover:text-red-500 cursor-pointer"
                          title="移除"
                          @click="removePreferredAccount(idx)"
                        >
                          <X class="h-3 w-3" />
                        </button>
                      </div>
                    </div>
                  </div>
                  <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                    按 #1 → #2 → #3 顺序优先挑选资源与落盘账号；高优网盘无源或冷却时自动顺延下一优先网盘，并跨优先账号合并剧集判重。
                  </p>
                </div>
              </div>

              <!-- 保存路径 -->
              <div>
                <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">
                  保存路径 <span class="text-red-500">*</span>
                </label>
                <div class="flex gap-2">
                  <Input v-model="state.savepath" placeholder="网盘保存路径，如 /转存目录/作品名(年份)" class="flex-1" />
                  <Button
                    v-if="state.tmdb_id || state.taskname.trim()"
                    variant="outline"
                    size="sm"
                    title="根据账号默认目录 / 监控源与 TMDB 分类重新推荐保存路径"
                    @click="triggerAutoFillSavepath(true)"
                  >
                    <Sparkles class="h-3.5 w-3.5 mr-1 text-amber-500" />
                    推荐路径
                  </Button>
                  <Button variant="outline" size="sm" @click="openPathBrowser">
                    <FolderOpen class="h-4 w-4 mr-1" />
                    浏览
                  </Button>
                </div>
                <!-- v2.41.3: 透明快捷双胶囊（落转存目录默认 vs 直达媒体库，一键切换并记住偏好） -->
                <div
                  v-if="savepathCandidates.transfer || savepathCandidates.library"
                  class="mt-2 flex flex-wrap gap-1.5"
                >
                  <button
                    v-if="savepathCandidates.transfer"
                    type="button"
                    class="inline-flex max-w-full items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[11px] transition cursor-pointer"
                    :class="
                      normalizeSavepath(state.savepath) === savepathCandidates.transfer.path
                        ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.1)] text-[hsl(var(--primary))] font-medium'
                        : 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] text-[hsl(var(--muted-foreground))] hover:border-[hsl(var(--primary)/0.5)] hover:text-[hsl(var(--foreground))]'
                    "
                    :title="`来源：${savepathCandidates.transfer.source}（点击切换并记住偏好）`"
                    @click="applySavepathCandidate('transfer', true)"
                  >
                    <span class="shrink-0">📥 落转存目录</span>
                    <span class="truncate font-mono opacity-85">{{ savepathCandidates.transfer.path }}</span>
                    <span class="shrink-0 rounded bg-black/5 px-1 text-[10px] dark:bg-white/10">
                      {{ savepathCandidates.transfer.source }}
                    </span>
                  </button>
                  <button
                    v-if="savepathCandidates.library"
                    type="button"
                    class="inline-flex max-w-full items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[11px] transition cursor-pointer"
                    :class="
                      normalizeSavepath(state.savepath) === savepathCandidates.library.path
                        ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.1)] text-[hsl(var(--primary))] font-medium'
                        : 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] text-[hsl(var(--muted-foreground))] hover:border-[hsl(var(--primary)/0.5)] hover:text-[hsl(var(--foreground))]'
                    "
                    :title="`来源：${savepathCandidates.library.source}（点击切换并记住偏好）`"
                    @click="applySavepathCandidate('library', true)"
                  >
                    <span class="shrink-0">🎬 直达媒体库</span>
                    <span class="truncate font-mono opacity-85">{{ savepathCandidates.library.path }}</span>
                    <span class="shrink-0 rounded bg-black/5 px-1 text-[10px] dark:bg-white/10">
                      {{ savepathCandidates.library.source }}
                    </span>
                  </button>
                </div>
              </div>
              <!-- F-064: 全网盘任务级自动搜源追更 + 115 自动换链 -->
              <div class="space-y-2 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] p-3">
                <label class="flex items-center gap-2 text-sm font-medium text-[hsl(var(--foreground))] cursor-pointer">
                  <input v-model="state.auto_search_enabled" type="checkbox" class="h-4 w-4 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]" />
                  自动从资源源搜索更新（全网盘适用）
                </label>
                <div v-if="state.auto_search_enabled" class="space-y-2 pl-6 text-xs text-[hsl(var(--muted-foreground))]">
                  <div class="flex flex-wrap items-center gap-2.5">
                    <label class="inline-flex items-center gap-1.5 cursor-pointer">
                      <input v-model="state.auto_search_keep_manual" type="checkbox" class="rounded" />
                      保留手动链接为备用
                    </label>
                    <select
                      v-model="state.auto_search_trigger"
                      class="h-7 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
                    >
                      <option value="both">定时 + 缺源/封禁时均触发</option>
                      <option value="when_outdated">落后新集时触发（对比 TMDB）</option>
                      <option value="on_missing">仅缺源或封禁时触发（最省配额）</option>
                      <option value="scheduled">按周期定时巡检新集</option>
                    </select>
                    <select
                      v-if="state.auto_search_trigger !== 'on_missing'"
                      v-model.number="state.auto_search_min_interval_minutes"
                      title="已有正常链接时的最小自动搜源间隔；缺源或链接被封禁时不受此冷却限制立即补救"
                      class="h-7 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
                    >
                      <option :value="0">巡检间隔：每 15 分钟（跟随全局）</option>
                      <option :value="60">巡检间隔：每 1 小时</option>
                      <option :value="120">巡检间隔：每 2 小时</option>
                      <option :value="180">巡检间隔：每 3 小时（推荐）</option>
                      <option :value="360">巡检间隔：每 6 小时</option>
                      <option :value="720">巡检间隔：每 12 小时</option>
                      <option :value="1440">巡检间隔：每 24 小时</option>
                    </select>
                  </div>
                  <p class="text-[11px] leading-relaxed">
                    <template v-if="state.auto_search_trigger === 'on_missing'">
                      已有正常链接时跳过定时搜源，仅当链接留空或失效/封禁时才自动搜索新源，最省搜源额度。
                    </template>
                    <template v-else-if="state.auto_search_trigger === 'when_outdated'">
                      定时巡检先核对已存集数与 TMDB 最新已播集：已追平直接跳过，仅在落后新集、缺源或链接封禁时才发起搜源。
                    </template>
                    <template v-else>
                      系统按所选冷却间隔自动巡检更全/更新的分享链（缺源或封禁时立即补救，不受冷却限制）；实际转存周期仍由下方「更新日模式 + 全局调度」控制。
                    </template>
                  </p>
                </div>
                <label v-if="currentDriveType() === '115'" class="flex items-center gap-2 text-xs text-[hsl(var(--muted-foreground))] cursor-pointer">
                  <input v-model="state.auto_update_115_shareurl" type="checkbox" class="h-3.5 w-3.5 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]" />
                  115 专属快速自动换链
                </label>
                <!-- F-078: 按集/期比对媒体库判重 + only_after_episode -->
                <div class="mt-2 space-y-2 border-t border-[hsl(var(--border))] pt-2">
                  <label class="flex items-center gap-2 text-xs font-medium text-[hsl(var(--foreground))] cursor-pointer">
                    <input v-model="state.dedup_library_episodes" type="checkbox" class="h-3.5 w-3.5 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]" />
                    按「作品 + 集/期号」比对媒体库跳过已有集（防重复转存）
                  </label>
                  <div class="flex items-center gap-2 pl-5 text-xs text-[hsl(var(--muted-foreground))]">
                    <span class="shrink-0">仅转存此集之后</span>
                    <Input
                      :model-value="state.only_after_episode ?? ''"
                      type="number"
                      min="1"
                      placeholder="留空不限，如 32"
                      class="h-7 w-36 text-xs"
                      @update:model-value="state.only_after_episode = $event && Number($event) > 0 ? Number($event) : null"
                    />
                  </div>
                  <div class="space-y-0.5 pt-1">
                    <label class="flex items-center gap-2 text-xs font-medium text-[hsl(var(--foreground))] cursor-pointer">
                      <input
                        v-model="state.auto_delete_on_complete"
                        type="checkbox"
                        class="h-3.5 w-3.5 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]"
                      />
                      订阅完成后自动删除追剧任务
                    </label>
                    <p class="pl-5 text-[11px] text-[hsl(var(--muted-foreground))]">
                      剧集已完结且追至最新集（或电影转存完成）并在联动同步结束后自动移除本任务，保留网盘文件与 STRM。
                    </p>
                  </div>
                </div>
              </div>
            </section>

            <!-- ===== TMDB 关联 ===== -->
            <section class="space-y-4">
              <h3 class="section-heading">
                TMDB 关联（可选）
              </h3>
              <div class="grid grid-cols-2 gap-3">
                <div>
                  <label class="field-label">TMDB ID</label>
                  <div class="flex gap-1.5">
                    <Input
                      :model-value="state.tmdb_id ?? ''"
                      type="number"
                      placeholder="如 12345"
                      class="flex-1"
                      @update:model-value="state.tmdb_id = $event ? Number($event) : null"
                    />
                    <Button variant="outline" size="sm" @click="openTmdbSearch">
                      <Search class="h-4 w-4" />
                    </Button>
                    <Button v-if="state.tmdb_id" variant="outline" size="sm" @click="clearTmdbSelection">
                      清除
                    </Button>
                  </div>
                </div>
                <div>
                  <label class="field-label">类型</label>
                  <select
                    v-model="state.tmdb_media_type"
                    class="field-input"
                  >
                    <option value="tv">剧集 (TV)</option>
                    <option value="movie">电影 (Movie)</option>
                  </select>
                </div>
              </div>

              <!-- TMDB 搜索面板 -->
              <div v-if="showTmdbSearch" class="rounded-md border border-[hsl(var(--border))] p-3 space-y-2">
                <div v-if="props.presetTmdb?.tmdb_search_reason" class="rounded-md bg-[hsl(var(--muted))] px-2.5 py-2 text-xs text-[hsl(var(--muted-foreground))]">
                  <span v-if="props.presetTmdb.tmdb_search_reason === 'ambiguous'">自动识别到多个可能结果，请手动确认正确的 TMDB 条目。</span>
                  <span v-else-if="props.presetTmdb.tmdb_search_reason === 'no-match'">未自动识别到 TMDB 条目，请手动搜索并关联。</span>
                  <span v-else>当前未配置 TMDB API Key，暂时无法自动搜索关联。</span>
                </div>
                <Input
                  v-model="tmdbQuery"
                  placeholder="输入剧集或电影名称搜索 TMDB（同时搜全部类型）..."
                  class="h-8 text-xs"
                  @keydown.enter="doTmdbSearch"
                />
                <div v-if="!tmdbSearchConfigured" class="text-xs text-amber-600 py-1 text-center">
                  未配置 TMDB API Key，无法返回搜索结果
                </div>
                <div v-if="tmdbSearching" class="flex items-center justify-center py-3">
                  <Loader2 class="h-4 w-4 animate-spin text-[hsl(var(--muted-foreground))]" />
                </div>
                <div v-else-if="tmdbResults.length === 0 && !tmdbQuery.trim()" class="text-xs text-[hsl(var(--muted-foreground))] py-2 text-center">
                  输入影视名称后可搜索并手动关联
                </div>
                <div v-else-if="tmdbResults.length === 0 && tmdbQuery.trim() && tmdbSearchConfigured" class="text-xs text-[hsl(var(--muted-foreground))] py-2 text-center">
                  未找到匹配的 TMDB 结果
                </div>
                <div v-else class="max-h-48 overflow-y-auto space-y-1">
                  <div
                    v-for="item in tmdbResults"
                    :key="`${item.media_type || 'tv'}-${item.id ?? item.name ?? ''}`"
                    class="flex items-center gap-2 px-2 py-1.5 rounded cursor-pointer hover:bg-[hsl(var(--accent))]"
                    @click="selectTmdb(item)"
                  >
                    <img
                      v-if="getTmdbPoster(item)"
                      :src="getTmdbPoster(item)"
                      class="h-10 w-7 rounded object-cover shrink-0"
                      alt=""
                    />
                    <div v-else class="h-10 w-7 rounded bg-[hsl(var(--muted))] flex items-center justify-center shrink-0">
                      <Search class="h-3 w-3 text-[hsl(var(--muted-foreground))]" />
                    </div>
                    <div class="min-w-0 flex-1">
                      <div class="flex items-center gap-1.5">
                        <p class="text-xs font-medium text-[hsl(var(--foreground))] truncate">{{ getTmdbTitle(item) }}</p>
                        <span
                          class="shrink-0 rounded px-1.5 py-0.5 text-[10px] font-medium"
                          :class="item.media_type === 'movie'
                            ? 'bg-amber-500/15 text-amber-700 dark:text-amber-300'
                            : 'bg-sky-500/15 text-sky-700 dark:text-sky-300'"
                        >
                          {{ item.media_type === 'movie' ? '电影' : '剧集' }}
                        </span>
                      </div>
                      <p class="text-[10px] text-[hsl(var(--muted-foreground))]">
                        {{ getTmdbYear(item) }} · ID: {{ item.id }}
                      </p>
                    </div>
                  </div>
                </div>
              </div>
            </section>

            <!-- ===== 命名与识别（直接展示单下拉选单：默认跟随全站，单击即可切换本任务规则） ===== -->
            <section class="space-y-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.18)] p-3.5">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="flex flex-wrap items-center gap-2">
                  <span class="text-xs font-semibold text-[hsl(var(--foreground))]">命名与识别</span>
                  <span
                    v-if="hasCustomNamingOverride"
                    class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[10px] font-medium text-amber-600 dark:text-amber-400"
                  >
                    已单独覆写
                  </span>
                </div>
                <div class="flex items-center gap-3">
                  <router-link
                    to="/settings?section=magic_regex"
                    class="text-[11px] font-medium text-[hsl(var(--primary))] hover:underline"
                  >
                    修改全站默认
                  </router-link>
                  <a
                    href="/docs#regex"
                    target="_blank"
                    rel="noopener noreferrer"
                    title="查看正则与模板变量说明（新页面打开）"
                    class="inline-flex items-center gap-1 text-[11px] font-normal text-[hsl(var(--primary))] hover:underline"
                  >
                    <BookOpen class="h-3.5 w-3.5" />
                    使用说明
                  </a>
                </div>
              </div>

              <!-- 唯一主下拉框：默认跟随全站，单击直接选本任务规则并按需展开细项 -->
              <div>
                <select
                  :value="unifiedNamingChoice"
                  class="field-input"
                  @change="handleUnifiedNamingChange"
                >
                  <option v-for="opt in unifiedNamingOptions" :key="opt.value" :value="opt.value">
                    {{ opt.label }}
                  </option>
                </select>
                <p
                  v-if="unifiedNamingChoice === 'default'"
                  class="mt-1.5 text-[11px] text-[hsl(var(--muted-foreground))]"
                >
                  默认自动套用「系统设置 → 识别与命名中心」全局规则，单击上方下拉框即可仅对本任务切换规则。
                </p>
                <div
                  v-else-if="selectedUnifiedNamingInfo && unifiedNamingChoice !== 'variety'"
                  class="mt-1.5 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--background)/0.7)] px-3 py-2 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]"
                >
                  <div class="text-[hsl(var(--foreground)/0.9)]">{{ selectedUnifiedNamingInfo.desc }}</div>
                  <div v-if="selectedUnifiedNamingInfo.example" class="mt-0.5 font-mono text-[10.5px] text-[hsl(var(--primary))]">
                    {{ selectedUnifiedNamingInfo.example }}
                  </div>
                </div>
              </div>

              <!-- 仅当选中「🎭 单独自定义综艺命名策略」时按需展开 -->
              <div
                v-if="unifiedNamingChoice === 'variety'"
                class="space-y-2.5 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background)/0.65)] p-3"
              >
                <div class="grid gap-2.5 sm:grid-cols-2">
                  <div>
                    <label class="mb-1 block text-[11px] text-[hsl(var(--muted-foreground))]">综艺集号策略</label>
                    <select v-model="state.variety_episode_mode" class="field-input !h-9 !text-xs">
                      <option value="">跟随全站默认</option>
                      <option value="slot">Emby 槽位编号 (slot · 推荐综艺)</option>
                      <option value="per_file">每文件顺延 (per_file)</option>
                      <option value="per_period">每期同号 (per_period)</option>
                    </select>
                  </div>
                  <div>
                    <label class="mb-1 block text-[11px] text-[hsl(var(--muted-foreground))]">加更/衍生版处理</label>
                    <select v-model="state.variety_extra_policy" class="field-input !h-9 !text-xs">
                      <option value="">跟随全站默认</option>
                      <option value="same_season">同季保留（默认）</option>
                      <option value="season00">独立归入 Season 00 (S00E...)</option>
                      <option value="exclude">排除跳过（加更/纯享/花絮不转存）</option>
                    </select>
                  </div>
                </div>
                <div class="space-y-1 rounded-lg bg-[hsl(var(--muted)/0.35)] px-2.5 py-2 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                  <div class="font-medium text-[hsl(var(--foreground))]">{{ activeVarietyDesc.title }}</div>
                  <p>{{ activeVarietyDesc.desc }}</p>
                  <p class="font-mono text-[10.5px] text-[hsl(var(--primary))]">示例：{{ activeVarietyDesc.example }}</p>
                </div>
              </div>

              <!-- 仅当选中「自定义正则改名（高级）」时按需展开 pattern / replace 与忽略扩展名 -->
              <div
                v-if="unifiedNamingChoice === 'custom_regex'"
                class="space-y-2.5 rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--background)/0.65)] p-3 text-xs"
              >
                <div>
                  <label class="field-label">匹配正则 (pattern)</label>
                  <Input v-model="state.pattern" placeholder="填写自定义正则表达式" />
                </div>
                <div>
                  <label class="field-label">替换字符串 (replace)</label>
                  <Input v-model="state.replace" placeholder="例如：{TASKNAME}.{SXX}E{E}.{EXT}" />
                </div>
                <label class="flex items-center gap-2 pt-0.5 text-xs text-[hsl(var(--foreground))] cursor-pointer">
                  <input v-model="state.ignore_extension" type="checkbox" class="h-4 w-4 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]" />
                  忽略扩展名（匹配与替换时不把 .mkv / .mp4 算入正则）
                </label>
              </div>

              <!-- 任务级 AI 识别兜底开关（v2.40.0） -->
              <div class="border-t border-[hsl(var(--border)/0.7)] pt-2.5">
                <label class="flex items-center gap-2 text-xs font-medium text-[hsl(var(--foreground))] cursor-pointer">
                  <input
                    v-model="state.ai_fallback_enabled"
                    type="checkbox"
                    class="h-3.5 w-3.5 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]"
                  />
                  启用 AI 识别兜底（可选，默认关闭）
                </label>
                <p class="mt-0.5 pl-5 text-[11px] text-[hsl(var(--muted-foreground))]">
                  仅当魔法规则与本地正则无法解析剧名/季集号时，自动调用全站「搜索与 AI 引擎」辅助识别重命名（连续失败 3 次自动熔断，不阻塞转存）。
                </p>
              </div>
            </section>

            <!-- ===== 自动解压（识别 zip / rar / 7z 压缩包并在转存后提交网盘云解压） ===== -->
            <section class="space-y-3">
              <h3 class="section-heading">自动解压</h3>
              <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.18)] p-3.5 space-y-2.5">
                <label class="flex items-start justify-between gap-3 cursor-pointer">
                  <div class="min-w-0">
                    <div class="text-xs font-semibold text-[hsl(var(--foreground))]">自动解压压缩包</div>
                    <p class="mt-0.5 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                      自动识别分享中的 <code class="rounded bg-[hsl(var(--muted))] px-1">zip / rar / 7z</code> 压缩包并允许转存，转存成功后自动提交网盘云解压（夸克 / UC 网盘原生支持，需网盘 SVIP 权益；单视频产物自动按任务规则重命名并刷新 STRM）。
                    </p>
                  </div>
                  <input
                    v-model="state.auto_unarchive_enable"
                    type="checkbox"
                    class="mt-0.5 h-4 w-4 shrink-0 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]"
                  />
                </label>

                <div
                  v-if="state.auto_unarchive_enable"
                  class="space-y-2 border-t border-[hsl(var(--border)/0.7)] pt-2.5 pl-1"
                >
                  <label class="flex items-center gap-2 text-xs text-[hsl(var(--foreground))] cursor-pointer">
                    <input
                      v-model="state.auto_unarchive_clean"
                      type="checkbox"
                      class="h-3.5 w-3.5 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]"
                    />
                    解压完成后删除原始压缩包
                  </label>
                  <label class="flex items-center gap-2 text-xs text-[hsl(var(--foreground))] cursor-pointer">
                    <input
                      v-model="state.auto_unarchive_clean_zipdir"
                      type="checkbox"
                      :disabled="!state.auto_unarchive_clean"
                      class="h-3.5 w-3.5 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]"
                    />
                    <span :class="!state.auto_unarchive_clean ? 'text-[hsl(var(--muted-foreground))]' : ''">
                      同时删除解压产生的同名占位目录
                    </span>
                  </label>
                </div>
              </div>
            </section>

            <!-- ===== 插件选项（紧凑折叠式，已内置的 auto_unarchive 不再重复展示） ===== -->
            <section v-if="plugins.filter((p) => p.plugin_key !== 'auto_unarchive').length > 0" class="space-y-4">
              <h3 class="section-heading">
                插件选项
              </h3>
              <div class="space-y-2">
                <div v-for="plugin in plugins.filter((p) => p.plugin_key !== 'auto_unarchive')" :key="plugin.plugin_key"
                  class="overflow-hidden rounded-[0.6rem] border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/30">
                  <!-- 标题行：点击展开/折叠 -->
                  <div class="flex items-center justify-between px-3 py-2 cursor-pointer transition-colors hover:bg-[hsl(var(--accent))]"
                    @click="togglePluginExpand(plugin.plugin_key)">
                    <div class="flex items-center gap-2">
                      <ChevronRight class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))] transition-transform"
                        :class="expandedPlugins.has(plugin.plugin_key) ? 'rotate-90' : ''" />
                      <span class="text-sm font-medium text-[hsl(var(--foreground))]">{{ plugin.plugin_key }}</span>
                    </div>
                    <!-- 启用开关（点击不冒泡） -->
                    <div @click.stop>
                      <input type="checkbox"
                        :checked="isPluginEnabled(plugin.plugin_key)"
                        @change="togglePluginEnabled(plugin.plugin_key, $event)"
                        class="h-4 w-4 rounded border-[hsl(var(--border))]" />
                    </div>
                  </div>
                  <!-- 展开内容 -->
                  <div v-if="expandedPlugins.has(plugin.plugin_key)" class="px-3 pb-3 space-y-2 border-t border-[hsl(var(--border))] bg-[hsl(var(--background))]">
                    <div v-for="field in plugin.task_config_fields" :key="field.key" class="space-y-0.5 pt-2">
                      <label class="field-label field-label--inline">{{ field.description || field.label || field.key }}</label>
                      <!-- switch -->
                      <div v-if="field.input_type === 'switch'" class="flex items-center">
                        <input type="checkbox"
                          :checked="state.addition[plugin.plugin_key]?.[field.key]"
                          class="h-4 w-4 rounded border-[hsl(var(--border))]"
                          @change="state.addition[plugin.plugin_key] = { ...(state.addition[plugin.plugin_key] || {}), [field.key]: ($event.target as HTMLInputElement).checked }" />
                      </div>
                      <!-- number -->
                      <Input v-else-if="field.input_type === 'number'" type="number"
                        :model-value="state.addition[plugin.plugin_key]?.[field.key] ?? ''"
                        class="h-8 text-sm"
                        @update:model-value="state.addition[plugin.plugin_key] = { ...(state.addition[plugin.plugin_key] || {}), [field.key]: $event ? Number($event) : null }" />
                      <!-- textarea -->
                      <textarea v-else-if="field.input_type === 'textarea'"
                        :value="state.addition[plugin.plugin_key]?.[field.key] ?? ''"
                        rows="2"
                        class="w-full rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2 py-1 text-sm"
                        @input="state.addition[plugin.plugin_key] = { ...(state.addition[plugin.plugin_key] || {}), [field.key]: ($event.target as HTMLTextAreaElement).value }" />
                      <!-- text/password -->
                      <Input v-else
                        :type="field.input_type === 'password' ? 'password' : 'text'"
                        :model-value="state.addition[plugin.plugin_key]?.[field.key] ?? ''"
                        class="h-8 text-sm"
                        @update:model-value="state.addition[plugin.plugin_key] = { ...(state.addition[plugin.plugin_key] || {}), [field.key]: $event }" />
                    </div>
                  </div>
                </div>
              </div>
            </section>

            <!-- ===== 调度配置 ===== -->
            <section class="space-y-4">
              <h3 class="section-heading">
                调度配置（可选）
              </h3>
              <div>
                <label class="field-label">更新日模式</label>
                <select
                  v-model="state.runweek_mode"
                  class="field-input"
                >
                  <option value="auto">自动（TMDB）</option>
                  <option value="manual">手动</option>
                </select>
              </div>
              <div v-if="state.runweek_mode === 'manual'">
                <label class="field-label">更新日（周几）</label>
                <div class="flex flex-wrap gap-2">
                  <button
                    v-for="day in weekdays"
                    :key="day.value"
                    type="button"
                    class="h-8 w-8 rounded-full text-xs font-medium border transition-colors"
                    :class="state.runweek.includes(day.value)
                      ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))] border-[hsl(var(--primary))]'
                      : 'bg-[hsl(var(--background))] text-[hsl(var(--foreground))] border-[hsl(var(--border))] hover:bg-[hsl(var(--accent))]'"
                    @click="toggleWeekday(day.value)"
                  >
                    {{ day.label }}
                  </button>
                </div>
              </div>
              <div>
                <label class="field-label">截止日期</label>
                <Input v-model="state.enddate" type="date" />
              </div>
            </section>

            <!-- ===== 高级选项（折叠） ===== -->
            <section class="space-y-3">
              <button
                type="button"
                class="flex w-full items-center justify-between section-heading hover:text-[hsl(var(--primary))] transition-colors"
                @click="advancedOpen = !advancedOpen"
              >
                <span>高级选项</span>
                <ChevronUp v-if="advancedOpen" class="h-4 w-4" />
                <ChevronDown v-else class="h-4 w-4" />
              </button>

              <div v-if="advancedOpen" class="space-y-4 pt-1">
                <label class="flex items-center gap-2 text-sm text-[hsl(var(--foreground))] cursor-pointer">
                  <input v-model="state.enabled" type="checkbox" class="h-4 w-4 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]" />
                  启用任务
                </label>

                <!-- 关联同步任务（可排序多选） -->
                <div>
                  <label class="field-label">关联同步任务</label>
                  <div
                    v-if="syncTasks.length === 0"
                    class="rounded-[0.6rem] border border-dashed border-[hsl(var(--border))] px-3 py-4 text-center text-xs text-[hsl(var(--muted-foreground))]"
                  >
                    暂无同步任务
                  </div>
                  <div v-else class="space-y-2.5">
                    <!-- 可选列表 -->
                    <div class="max-h-44 overflow-y-auto rounded-[0.6rem] border border-[hsl(var(--border))] bg-[hsl(var(--background))]">
                      <label
                        v-for="st in syncTasks"
                        :key="st.uid"
                        class="sync-option"
                        :class="{ 'sync-option--on': state.sync_task_uids.includes(st.uid) }"
                      >
                        <input
                          type="checkbox"
                          class="sr-only"
                          :checked="state.sync_task_uids.includes(st.uid)"
                          @change="
                            state.sync_task_uids.includes(st.uid)
                              ? state.sync_task_uids = state.sync_task_uids.filter(u => u !== st.uid)
                              : state.sync_task_uids = [...state.sync_task_uids, st.uid]
                          "
                        />
                        <span class="sync-option__box"><Check class="h-3 w-3" /></span>
                        <span class="sync-option__name">{{ st.name }}</span>
                      </label>
                    </div>
                    <!-- 已选执行顺序 -->
                    <div
                      v-if="state.sync_task_uids.length > 0"
                      class="rounded-[0.6rem] border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/30 p-2"
                    >
                      <div class="mb-1.5 flex items-center justify-between gap-2 px-0.5">
                        <span class="text-[11px] font-medium text-[hsl(var(--foreground))]/75">
                          执行顺序 · {{ state.sync_task_uids.length }} 项
                        </span>
                        <span class="text-[11px] text-[hsl(var(--muted-foreground))]">拖拽或用箭头调整</span>
                      </div>
                      <div class="space-y-1">
                        <div
                          v-for="(uid, index) in state.sync_task_uids"
                          :key="uid"
                          class="sync-order"
                          :class="{ 'sync-order--dragging': syncDragIndex === index }"
                          draggable="true"
                          @dragstart="onSyncDragStart(index, $event)"
                          @dragover.prevent="onSyncDragOver(index, $event)"
                          @drop="onSyncDrop(index)"
                          @dragend="onSyncDragEnd"
                        >
                          <GripVertical class="sync-order__grip" />
                          <span class="sync-order__index">{{ index + 1 }}</span>
                          <span class="sync-order__name">{{ syncTasks.find(s => s.uid === uid)?.name || uid }}</span>
                          <button
                            type="button"
                            class="icon-action h-6 w-6"
                            title="上移"
                            :disabled="index === 0"
                            @click="moveSyncTask(index, -1)"
                          >
                            <ArrowUp class="h-3 w-3" />
                          </button>
                          <button
                            type="button"
                            class="icon-action h-6 w-6"
                            title="下移"
                            :disabled="index === state.sync_task_uids.length - 1"
                            @click="moveSyncTask(index, 1)"
                          >
                            <ArrowDown class="h-3 w-3" />
                          </button>
                        </div>
                      </div>
                    </div>
                  </div>
                </div>

                <!-- 排序索引 -->
                <div>
                  <label class="field-label">排序索引 (sort_index)</label>
                  <Input
                    :model-value="state.sort_index ?? ''"
                    type="number"
                    placeholder="排序优先级"
                    @update:model-value="state.sort_index = $event ? Number($event) : null"
                  />
                </div>

                <!-- 起始文件ID -->
                <div>
                  <label class="field-label">起始文件ID (startfid)</label>
                  <div class="flex gap-2">
                    <Input v-model="state.startfid" placeholder="从此fid开始转存" class="flex-1" />
                    <Button variant="outline" size="sm" @click="openStartfidPicker" :disabled="!state.shareurl.trim()">
                      <FileText class="h-4 w-4 mr-1" />
                      选择
                    </Button>
                  </div>
                </div>

                <!-- 更新子目录 -->
                <div>
                  <label class="field-label">更新子目录 (update_subdir)</label>
                  <Input v-model="state.update_subdir" placeholder="如 Season 1" />
                </div>

                <!-- 子目录重存模式 -->
                <div>
                  <label class="field-label">子目录重存模式</label>
                  <select
                    v-model="state.update_subdir_resave_mode"
                    class="field-input"
                  >
                    <option value="none">不重存</option>
                    <option value="resave">重存新文件</option>
                    <option value="resave_all">全量重存</option>
                  </select>
                </div>
              </div>
            </section>
          </div>

          <!-- Footer -->
          <div class="modal-bar flex items-center justify-between border-t border-[hsl(var(--border))] px-6 py-4">
            <Button variant="outline" size="sm" class="rounded-full" @click="handleRunOnce" :disabled="submitting">
              <Play class="h-4 w-4 mr-1" />
              运行一次
            </Button>
            <div class="flex items-center gap-3">
              <Button variant="outline" size="sm" class="rounded-full" @click="resetAndClose">取消</Button>
              <Button size="sm" class="rounded-full" :disabled="submitting" @click="handleSubmit">
                <Loader2 v-if="submitting" class="mr-1.5 h-4 w-4 animate-spin" />
                {{ isEditing ? '保存修改' : '创建任务' }}
              </Button>
            </div>
          </div>
        </div>
      </div>
    </Transition>

    <!-- 资源搜索弹窗 -->
    <ResourceSearchDialog
      v-model:visible="showResourceSearch"
      :initial-query="resourceSearchQuery"
      :drive-type="resourceSearchDriveType"
      :drive-types="resourceSearchDriveTypes"
      :multi-select="true"
      :actions="resourceSearchActions"
      :preview-context="sharePreviewContext"
      @select="onResourceSelected"
      @action="onResourceAction"
    />

    <!-- 备用链接预览：与主链接预览一致（可刷新/导航/选目录/勾选文件按选转存），选目录写回该条备用链接 -->
    <SharePreviewDialog
      v-model:visible="backupPreviewVisible"
      :shareurl="backupPreviewUrl"
      :readonly="false"
      :selectable-files="true"
      :preview-context="sharePreviewContext"
      :z-index="110"
      @passcode-applied="onBackupPasscodeApplied"
      @pick-folder="onPickBackupFolder"
      @transfer-selected="onPreviewTransferSelected($event, 'backup')"
      @set-only-after="onPreviewSetOnlyAfter"
    />
  </Teleport>
</template>

<style scoped>
.sheet-right-enter-active,
.sheet-right-leave-active {
  transition: opacity 0.2s ease;
}
.sheet-right-enter-active > div:last-child,
.sheet-right-leave-active > div:last-child {
  transition: transform 0.32s cubic-bezier(0.32, 0.72, 0, 1);
}
.sheet-right-enter-from,
.sheet-right-leave-to {
  opacity: 0;
}
.sheet-right-enter-from > div:last-child,
.sheet-right-leave-to > div:last-child {
  transform: translateX(100%);
}

/* ===== 关联同步任务：可选行（iOS 分组列表风格，自绘勾选框代替原生 checkbox） ===== */
.sync-option {
  display: flex;
  align-items: center;
  gap: 0.55rem;
  padding: 0.5rem 0.7rem;
  font-size: 0.78rem;
  color: hsl(var(--foreground));
  cursor: pointer;
  transition: background-color 0.15s ease;
}

.sync-option + .sync-option {
  border-top: 1px solid hsl(var(--border) / 0.7);
}

.sync-option:hover {
  background: hsl(var(--accent));
}

.sync-option--on {
  background: hsl(var(--primary) / 0.07);
}

.sync-option--on:hover {
  background: hsl(var(--primary) / 0.12);
}

.sync-option__box {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 1.05rem;
  width: 1.05rem;
  flex-shrink: 0;
  border-radius: 0.35rem;
  border: 1.5px solid hsl(var(--border));
  background: hsl(var(--background));
  color: transparent;
  transition:
    background-color 0.16s cubic-bezier(0.32, 0.72, 0, 1),
    border-color 0.16s ease,
    color 0.16s ease;
}

.sync-option--on .sync-option__box {
  border-color: hsl(var(--primary));
  background: hsl(var(--primary));
  color: hsl(var(--primary-foreground));
}

/* 原生 checkbox 被 sr-only 隐藏，用 focus-within 补回键盘焦点可见性 */
.sync-option:focus-within .sync-option__box {
  box-shadow: 0 0 0 3px hsl(var(--ring) / 0.25);
}

.sync-option__name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.sync-option--on .sync-option__name {
  font-weight: 500;
}

/* ===== 关联同步任务：执行顺序行 ===== */
.sync-order {
  display: flex;
  align-items: center;
  gap: 0.4rem;
  padding: 0.3rem 0.35rem 0.3rem 0.2rem;
  border-radius: 0.5rem;
  border: 1px solid hsl(var(--border));
  background: hsl(var(--background));
  font-size: 0.75rem;
  color: hsl(var(--foreground));
  transition:
    box-shadow 0.18s ease,
    opacity 0.18s ease;
}

.sync-order:hover {
  box-shadow: 0 2px 8px rgb(0 0 0 / 0.06);
}

.sync-order--dragging {
  opacity: 0.45;
}

.sync-order__grip {
  height: 0.85rem;
  width: 0.85rem;
  flex-shrink: 0;
  color: hsl(var(--muted-foreground));
  cursor: grab;
}

.sync-order__index {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 1.15rem;
  width: 1.15rem;
  flex-shrink: 0;
  border-radius: 9999px;
  background: hsl(var(--primary) / 0.12);
  color: hsl(var(--primary));
  font-size: 0.625rem;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.sync-order__name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
