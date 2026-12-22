<script setup lang="ts">
import { fetchTMDBConfig, type EpisodeOrder } from '@/api/tmdb'
import type { TMDBConfig } from '@/types/tmdb'
import { computed, defineAsyncComponent, onMounted, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { useModalLeaveGuard } from '@/lib/useModalLeaveGuard'
import { ChevronDown, ChevronRight, ChevronUp, Copy, Folder, FolderOpen, History, ListChecks, Loader2, Pencil, Play, Plus, Radar, RefreshCw, RotateCcw, Search, Sparkles, Trash2, TriangleAlert, X, Zap } from 'lucide-vue-next'
import { browseStorageDir, fetchStorageSources } from '@/api/organizeHub'
import type { StorageEntryItem, StorageSourceItem } from '@/types/organizeHub'

import {
  applyOrganizeTask,
  cloneOrganizeTask,
  createMonitorSource,
  createOrganizeTask,
  deleteMonitorSource,
  deleteOrganizeTask,
  fetchEpisodeMode,
  fetchMonitorSources,
  fetchOrganizeTasks,
  planOrganizeTask,
  scanMonitorSource,
  updateMonitorSource,
  updateOrganizeTask,
} from '@/api/monitorOrganize'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Skeleton } from '@/components/ui/skeleton'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import BaseModal from '@/components/ui/BaseModal.vue'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { useToast } from '@/composables/useToast'
import { useLicensePolicy } from '@/composables/useLicensePolicy'
import ProFeatureBadge from '@/components/ui/pro-badge/ProFeatureBadge.vue'
import { useDriveAccountsQuery } from '@/hooks/queries/extensions'
import { useNamingCenterAdvancedQuery } from '@/hooks/queries/settings'
import { DRIVE_ACCOUNT_READ, TASK_READ, TASK_RUN, TASK_WRITE } from '@/constants/permissions'
import { fetchDramaQualityPolicy } from '@/api/systemSettings'
import {
  buildUpgradeAlignPayload,
  findMismatchedWashOrganizeTasks,
  findUpgradeTasksWithQualityTokens,
  isDramaWashActive,
} from '@/lib/washLinkage'
import type { DramaQualityPolicyConfig } from '@/types/systemSettings'
import { formatBytes } from '@/lib/capacity'
import { extractErrorMessage } from '@/lib/driveAuth'
import {
  POST_ACTION_OPTIONS,
  actionTypeText,
  formatTime,
  mediaTypeText,
  dirLayoutText,
  normalizeDirLayout,
  normalizePostActions,
  organizeErrorText,
  pollText,
} from '@/lib/monitorOrganize'
import { useAuthStore } from '@/stores/auth'
import {
  MONITOR_MODE_META,
  MONITOR_MODE_SIMPLE_OPTIONS,
  getMonitorModeMeta,
  isCloud115OfflineDir,
  type MonitorConflictPolicy,
  type MonitorDirLayout,
  type MonitorDedupePolicy,
  type MonitorMode,
  type MonitorPostAction,
  type MonitorSourceItem,
  type MonitorSourcePayload,
  type MonitorSourceType,
  type MonitorWashRules,
  type OrganizeTaskItem,
  type OrganizeTaskPayload,
  type ScanPreviewResult,
  type VarietyEpisodeMode,
  type VarietyExtraPolicy,
} from '@/types/monitorOrganize'

import {
  fetchRedundantSettings,
  type RedundantAccountSettingsResult,
} from '@/api/opsCenter'
import MonitorModal from './MonitorModal.vue'
import OrganizeRunDrawer from './OrganizeRunDrawer.vue'

const auth = useAuthStore()
const router = useRouter()
const canRead = computed(() => auth.permissions.includes(TASK_READ))
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const canRun = computed(() => auth.permissions.includes(TASK_RUN))
const canReadDriveAccounts = computed(() => auth.permissions.includes(DRIVE_ACCOUNT_READ))
const { toast } = useToast()
const { status: licenseStatus, isPro } = useLicensePolicy()
const washPaused = computed(() => licenseStatus.value && !(licenseStatus.value.effective_policy?.allow_smart_wash ?? isPro.value))
const { data: driveAccounts } = useDriveAccountsQuery(() => canReadDriveAccounts.value)
const { data: namingCenterData } = useNamingCenterAdvancedQuery()
const customNamingTemplates = computed(() => namingCenterData.value?.custom_naming_templates || [])

function monitorAccountRestriction(account: { account_role?: string; role?: string; enabled?: boolean }) {
  const role = String(account.account_role || account.role || '').trim().toLowerCase()
  if (role === 'sub_player' || role === 'playback_only') return '仅用于播放子号，不可用于监控整理'
  if (role === 'cas_backup') return '仅用于备份，不可用于监控整理'
  if (role && role !== 'standalone' && role !== 'master') return '不可用于监控整理'
  return account.enabled === false ? '已禁用' : ''
}

const availableDriveAccounts = computed(() =>
  (driveAccounts.value || []).filter((acc) => !monitorAccountRestriction(acc)),
)
// v2.46.3: 仅支持离线下载功能的网盘才出现在「离线磁力目录」下拉列表（排除不支持离线的夸克 / UC / 阿里 / 光鸭 / 移动 139）
const OFFLINE_CAPABLE_DRIVE_TYPES = new Set(['115', '123pan', 'baidu', 'xunlei', 'cloud189'])
const offlineCapableDriveAccounts = computed(() =>
  availableDriveAccounts.value.filter((acc) =>
    OFFLINE_CAPABLE_DRIVE_TYPES.has(String(acc.drive_type || '').trim().toLowerCase()),
  ),
)
const selectableDriveAccounts = computed(() =>
  isOfflineSourceForm.value ? offlineCapableDriveAccounts.value : availableDriveAccounts.value,
)
const SOURCE_TYPE_OPTIONS: { value: MonitorSourceType; label: string }[] = [
  { value: 'account', label: '网盘账号' },
  { value: 'offline', label: '离线磁力目录' },
  { value: 'local', label: '本地目录' },
]

const monitorModeSelectOptions = computed(() => {
  const cur = taskDialog.sourceForm.monitor_mode || 'auto'
  if (cur === 'auto' || cur === 'full_poll') return MONITOR_MODE_SIMPLE_OPTIONS
  // 115 勾选「含 115 离线下载」使用 recent_poll，其余存量显式枚举保留回显选项
  const legacy = MONITOR_MODE_META.find((m) => m.value === cur)
  return legacy ? [...MONITOR_MODE_SIMPLE_OPTIONS, legacy] : MONITOR_MODE_SIMPLE_OPTIONS
})

const isInline115Account = computed(() => {
  if (taskDialog.sourceForm.source_type === 'local') return false
  const acc = availableDriveAccounts.value.find((item) => item.name === taskDialog.sourceForm.account_name)
  return String(acc?.drive_type || '').trim().toLowerCase() === '115'
})

const has115OfflineDownloads = computed({
  get: () => taskDialog.sourceForm.monitor_mode === 'recent_poll' || taskDialog.sourceForm.source_type === 'offline' || isCloud115OfflineDir(taskDialog.sourceForm.dir_path),
  set: (checked: boolean) => {
    taskDialog.sourceForm.monitor_mode = checked ? 'recent_poll' : 'auto'
  },
})

function inferInlineDriveMismatchWarning(sourceType: MonitorSourceType, accountName: string, mode: MonitorMode): string {
  if (mode === 'auto' || mode === 'full_poll' || mode === 'recent_poll') return ''
  if (mode === 'local_watch' && sourceType !== 'local') {
    return '当前选的是网盘账号，不支持本地实时监听，保存后运行时会自动回落为该网盘最优策略。'
  }
  if (sourceType === 'local' && mode !== 'local_watch') {
    return '当前选的是本地目录，建议改用「智能增量（推荐）」。'
  }
  const acc = availableDriveAccounts.value.find((item) => item.name === accountName)
  const dt = String(acc?.drive_type || '').trim().toLowerCase()
  if (!dt) return ''
  if (mode === 'life_event' && dt !== '115') {
    return `当前账号是 ${acc?.name || dt}（非 115），不支持 115 生活事件，运行时会自动回落为该网盘最优策略。`
  }
  if (mode === 'life_event' && dt === '115' && (sourceType === 'offline' || isCloud115OfflineDir(taskDialog.sourceForm.dir_path))) {
    return '115 离线下载不会生成生活事件，用「115 生活事件」监控离线目录会导致 115 App 离线漏检，建议勾选「此目录含 115 离线下载」或改选「智能增量（推荐）」。'
  }
  if (mode === 'fast_listall' && dt !== 'baidu') {
    return `当前账号是 ${acc?.name || dt}（非百度网盘），不支持百度 listall，运行时会自动回落为该网盘最优策略。`
  }
  if (mode === 'mtime_prune' && !['cloud189', 'cloud139', 'aliyun'].includes(dt)) {
    return `当前账号是 ${acc?.name || dt}，其目录修改时间不一定可靠，建议保持「智能增量（推荐）」。`
  }
  return ''
}

function inferInlineAutoStrategyText(sourceType: MonitorSourceType, accountName: string): { label: string; hint: string } {
  if (sourceType === 'local') {
    return {
      label: '本地实时监听 (inotify)',
      hint: '新落盘视频实时感知并防抖触发，同时保留低频 mtime 剪枝轮询兜底（兼容 SMB/NFS/FUSE）。',
    }
  }
  const acc = availableDriveAccounts.value.find((item) => item.name === accountName)
  const dt = String(acc?.drive_type || '').trim().toLowerCase()
  if (dt === '115') {
    if (sourceType === 'offline' || isCloud115OfflineDir(taskDialog.sourceForm.dir_path)) {
      return {
        label: '站内直推 + 定时兜底（115 离线目录避开生活事件）',
        hint: '115 离线下载不会生成生活事件；离线目录自动改走站内直推 + 定时兜底，避免漏检或等 6 小时对账。',
      }
    }
    return {
      label: '115 生活事件 + 站内直推',
      hint: '通过 115 生活日志秒级感知上传/转存/改名/移动，无变更时 0 次列目录（若目录含 115 离线下载，请勾选下方复选框）。',
    }
  }
  if (dt === 'cloud189' || dt === 'cloud139' || dt === 'aliyun') {
    return {
      label: '目录时间剪枝 + 站内直推',
      hint: '自动跳过未变动子目录节省 70%+ API 配额；已配开放平台 Token 的阿里云盘额外启用 openFile/search 定向无变更短路。',
    }
  }
  if (dt === 'baidu') {
    const cleanDir = String(taskDialog.sourceForm.dir_path || '').trim().replace(/\/+$/, '') || '/'
    if (cleanDir === '/') {
      return {
        label: '站内直推 + 定时兜底（根目录跳过 listall）',
        hint: '监控目录为百度根目录 / 时为防全盘触顶自动回退站内直推 + 定时兜底；指向具体子目录（如 /待整理）即可启用 listall 水位增量拉取。',
      }
    }
    return {
      label: '百度 listall 水位增量 + 站内直推',
      hint: '非根目录监控源优先走 xpan listall 按时间水位早停拉取，每 6 小时全量对账防漏。',
    }
  }
  if (dt === 'quark' || dt === 'uc' || dt === '123pan' || dt === 'pan123' || dt === 'xunlei' || dt === 'guangya') {
    return {
      label: '站内直推 + 定时兜底',
      hint: '该网盘无官方事件推送；站内追剧转存/离线完成后 8 秒自动直推定向快扫，定时轮询仅作外部上传兜底。',
    }
  }
  return {
    label: '智能增量（推荐）',
    hint: '创建后由后端按所选网盘协议自动启用最优增量监控策略。',
  }
}
const OFFLINE_DEFAULT_EXCLUDES = '.td,.!qb,.!ut,.part,.downloading,.tmp,.bt.td,.xltd,.aria2,.cfg,.torrent,.bc!,.___'

function applyMpAutoFormatTemplates() {
  taskDialog.form.movie_rename_template = '{title_dot}.{year}.{media_tags}{ext}'
  taskDialog.form.tv_rename_template = '{title}.S{season}E{episode}.{media_tags}{ext}'
  toast.success('已套用 MoviePilot 风格自动画质/多版本模板（自动区分 HDR / SDR / 杜比 / 帧率 / 分辨率）')
}

function applyCustomNamingTemplate(event: Event) {
  const sel = event.target as HTMLSelectElement
  const tplId = String(sel.value || '').trim()
  if (!tplId) return
  const tpl = customNamingTemplates.value.find((item) => item.id === tplId)
  if (tpl) {
    taskDialog.form.movie_rename_template = tpl.movie_template
    taskDialog.form.tv_rename_template = tpl.tv_template
    toast.success(`已套用自定义模板「${tpl.name}」`)
  }
  sel.value = ''
}

function resetNamingTemplatesToRecommended() {
  taskDialog.form.movie_dir_template = ''
  taskDialog.form.tv_dir_template = ''
  taskDialog.form.season_folder_template = ''
  taskDialog.form.movie_rename_template = ''
  taskDialog.form.tv_rename_template = ''
  toast.success('已恢复推荐默认命名模板（继承全站「识别与命名中心」配置）')
}

type TaskScenarioPresetId = 'drama_ingest' | 'offline_archive' | 'rename_inplace'

const TASK_SCENARIO_PRESETS: Array<{
  id: TaskScenarioPresetId
  title: string
  badge: string
  desc: string
}> = [
  {
    id: 'drama_ingest',
    title: '追剧自动入库',
    badge: '最常用',
    desc: '监控网盘转存目录 → 自动识别移动入库 → 联动生成 STRM + NFO + 刷新媒体库',
  },
  {
    id: 'offline_archive',
    title: '离线下载自动归档',
    badge: '防半成品',
    desc: '过滤 .part/.td 临时文件，停稳 2 轮扫描后再归档入库，自动清掉空目录',
  },
  {
    id: 'rename_inplace',
    title: '原地重命名不挪目录',
    badge: '轻量安全',
    desc: '保持现有文件夹层级不动，仅按 TMDB 规范视频文件名，不新建也不删目录',
  },
]

const activeScenarioPreset = ref<TaskScenarioPresetId | ''>('')

function applyScenarioPreset(presetId: TaskScenarioPresetId) {
  activeScenarioPreset.value = presetId
  if (presetId === 'drama_ingest') {
    taskDialog.sourceForm.source_type = 'account'
    taskDialog.sourceForm.recursive = true
    taskDialog.sourceForm.poll_seconds = 600
    taskDialog.sourceForm.settle_scans = 0
    if (!taskDialog.sourceForm.account_name && availableDriveAccounts.value[0]?.name) {
      taskDialog.sourceForm.account_name = availableDriveAccounts.value[0].name
    }
    const defaults = getAccountDefaultDirs(taskDialog.sourceForm.account_name)
    if (!taskDialog.sourceForm.dir_path && defaults.transferDir) {
      taskDialog.sourceForm.dir_path = defaults.transferDir
    }
    if (!taskDialog.form.target_root && defaults.libraryRoot) {
      taskDialog.form.target_root = defaults.libraryRoot
    }
    taskDialog.form.action_type = 'move'
    taskDialog.form.dir_layout = 'auto'
    taskDialog.form.conflict_policy = 'redundant'
    taskDialog.form.use_tmdb = true
    taskDialog.form.ai_enabled = true
    taskDialog.form.clean_empty_dirs = true
    taskDialog.form.no_new_dirs = false
    taskDialog.form.post_actions = ['strm', 'nfo', 'refresh']
    if (!taskDialog.form.name.trim()) taskDialog.form.name = '追剧自动入库'
    toast.success('已套用「追剧自动入库」推荐参数，请确认源目录与目标库后保存')
    return
  }
  if (presetId === 'offline_archive') {
    selectInlineSourceType('offline')
    taskDialog.sourceForm.recursive = true
    if (!taskDialog.sourceForm.account_name && offlineCapableDriveAccounts.value[0]?.name) {
      taskDialog.sourceForm.account_name = offlineCapableDriveAccounts.value[0].name
    }
    if (!taskDialog.sourceForm.dir_path.trim()) {
      taskDialog.sourceForm.dir_path = '/离线下载'
    }
    const defaults = getAccountDefaultDirs(taskDialog.sourceForm.account_name)
    if (!taskDialog.form.target_root && defaults.libraryRoot) {
      taskDialog.form.target_root = defaults.libraryRoot
    }
    taskDialog.form.action_type = 'move'
    taskDialog.form.dir_layout = 'auto'
    taskDialog.form.conflict_policy = 'redundant'
    taskDialog.form.use_tmdb = true
    taskDialog.form.ai_enabled = true
    taskDialog.form.clean_empty_dirs = true
    taskDialog.form.no_new_dirs = false
    taskDialog.form.post_actions = ['strm', 'refresh']
    if (!taskDialog.form.name.trim()) taskDialog.form.name = '离线下载自动归档'
    toast.success('已套用「离线下载自动归档」参数（已开启临时文件排除与 2 轮停稳等待）')
    return
  }
  taskDialog.form.action_type = 'rename'
  taskDialog.form.use_tmdb = true
  taskDialog.form.ai_enabled = true
  taskDialog.form.clean_empty_dirs = false
  taskDialog.form.no_new_dirs = false
  taskDialog.form.post_actions = ['strm', 'refresh']
  if (!taskDialog.form.name.trim()) taskDialog.form.name = '原地重命名整理'
  toast.success('已套用「原地重命名不挪目录」参数，不会改动原有文件夹结构')
}

function renderSampleTemplate(rawTpl: string, fallbackTpl: string, vars: Record<string, string>): string {
  const tpl = rawTpl.trim() || fallbackTpl
  if (tpl.startsWith('$')) {
    if (tpl === '$AUTO_MEDIA_TAGS') {
      return vars.season
        ? `${vars.title}.S${vars.season}E${vars.episode}.${vars.media_tags}${vars.ext}`
        : `${vars.title_dot}.${vars.year}.${vars.media_tags}${vars.ext}`
    }
    return vars.season
      ? `${vars.title}.S${vars.season}E${vars.episode}${vars.ext}（规则 ${tpl}）`
      : `${vars.title}.${vars.year}${vars.ext}（规则 ${tpl}）`
  }
  return tpl
    .replace(/\{title_dot\}/g, vars.title_dot || vars.title)
    .replace(/\{title\}/g, vars.title)
    .replace(/\{year\}/g, vars.year)
    .replace(/\{tmdb_id\}/g, vars.tmdb_id || '')
    .replace(/\{tmdbid\}/g, vars.tmdbid || vars.tmdb_id || '')
    .replace(/\{season:02d\}/g, vars.season || '01')
    .replace(/\{season\}/g, vars.season || '01')
    .replace(/\{episode:02d\}/g, vars.episode || '01')
    .replace(/\{episode\}/g, vars.episode || '01')
    .replace(/\{media_tags\}/g, vars.media_tags || '2160p.HDR')
    .replace(/\{ext\}/g, vars.ext || '.mkv')
}

const tmdbConfig = ref<TMDBConfig | null>(null)
const appendFolderTmdbId = computed(() => tmdbConfig.value?.append_folder_tmdb_id === true)
const defaultDirTemplate = '{title} ({year})'
const dirPlaceholder = computed(() =>
  appendFolderTmdbId.value ? `${defaultDirTemplate} [tmdbid={tmdb_id}]` : defaultDirTemplate,
)

function renderSampleDirectory(template: string, vars: Record<string, string> & { tmdb_id: string }) {
  const dir = renderSampleTemplate(template, defaultDirTemplate, vars)
  return appendFolderTmdbId.value && !/tmdbid\s*=|tmdb_id\s*=/i.test(dir)
    ? `${dir} [tmdbid=${vars.tmdb_id}]`
    : dir
}

const sampleTreePreview = computed(() => {
  const rawRoot = String(taskDialog.form.target_root || taskDialog.sourceForm.dir_path || '/媒体库').trim().replace(/\/+$/, '') || '/媒体库'
  const layout = taskDialog.form.dir_layout
  const movieDir = renderSampleDirectory(taskDialog.form.movie_dir_template, {
    title: '沙丘2',
    title_dot: '沙丘2',
    year: '2024',
    tmdb_id: '693134',
    tmdbid: '693134',
  })
  const tvDir = renderSampleDirectory(taskDialog.form.tv_dir_template, {
    title: '三体',
    title_dot: '三体',
    year: '2023',
    tmdb_id: '108545',
    tmdbid: '108545',
  })
  const seasonDir = renderSampleTemplate(taskDialog.form.season_folder_template, 'Season {season:02d}', {
    title: '三体',
    title_dot: '三体',
    year: '2023',
    season: '01',
    tmdb_id: '108545',
    tmdbid: '108545',
  })
  const movieDefault = tmdbConfig.value?.guessit_tmdb_movie_rename_template?.trim() || '{title}.{year}{ext}'
  const tvDefault = tmdbConfig.value?.guessit_tmdb_tv_rename_template?.trim() || '{title}.S{season}E{episode}{ext}'
  const movieFile = renderSampleTemplate(taskDialog.form.movie_rename_template, movieDefault, {
    title: '沙丘2',
    title_dot: '沙丘2',
    year: '2024',
    tmdb_id: '693134',
    tmdbid: '693134',
    media_tags: '2160p.HDR.DV',
    ext: '.mkv',
  })
  const tvFile = renderSampleTemplate(taskDialog.form.tv_rename_template, tvDefault, {
    title: '三体',
    title_dot: '三体',
    year: '2023',
    season: '01',
    episode: '01',
    tmdb_id: '108545',
    tmdbid: '108545',
    media_tags: '1080p.WEB-DL',
    ext: '.mkv',
  })
  if (isRename.value) {
    const srcDir = String(taskDialog.sourceForm.dir_path || '/待整理').trim().replace(/\/+$/, '') || '/待整理'
    return {
      movie: `${srcDir}/.../${movieFile}`,
      tv: `${srcDir}/.../${tvFile}`,
    }
  }
  if (layout === 'flat') {
    return {
      movie: `${rawRoot}/${movieDir}/${movieFile}`,
      tv: `${rawRoot}/${tvDir}/${seasonDir}/${tvFile}`,
    }
  }
  if (layout === 'source') {
    return {
      movie: `${rawRoot}/<沿用源目录>/${movieFile}`,
      tv: `${rawRoot}/<沿用源目录>/${tvFile}`,
    }
  }
  if (layout === 'keep_category') {
    return {
      movie: `${rawRoot}/<源分类>/${movieDir}/${movieFile}`,
      tv: `${rawRoot}/<源分类>/${tvDir}/${seasonDir}/${tvFile}`,
    }
  }
  return {
    movie: `${rawRoot}/电影/外语电影/${movieDir}/${movieFile}`,
    tv: `${rawRoot}/剧集/国产剧/${tvDir}/${seasonDir}/${tvFile}`,
  }
})

// 表单脏态防误关与可操作排障提示
const taskDialogSnapshot = ref('')
const taskDirtyConfirmOpen = ref(false)
const taskDialogError = ref<{ message: string; fixLabel?: string; fixPath?: string } | null>(null)

function serializeTaskDialog(): string {
  return JSON.stringify({
    sourceForm: taskDialog.sourceForm,
    form: taskDialog.form,
  })
}

const isTaskDialogDirty = computed(() => {
  if (!taskDialog.visible || !taskDialogSnapshot.value) return false
  return serializeTaskDialog() !== taskDialogSnapshot.value
})

function resolveQuickFixForError(msg: string): { fixLabel?: string; fixPath?: string } {
  const s = String(msg || '')
  if (/TMDB|tmdb|API\s*Key|api_key/i.test(s)) {
    return { fixLabel: '去配置 TMDB Key', fixPath: '/settings?section=engines&sub=tmdb' }
  }
  if (/AI|大模型|OpenAI|LLM/i.test(s)) {
    return { fixLabel: '去配置 AI 模型', fixPath: '/settings?section=engines&sub=ai' }
  }
  if (/Cookie|cookie|登录|过期|失效|Token|token|鉴权|未找到账号|未授权|401|账号/i.test(s)) {
    return { fixLabel: '去网盘账号修复', fixPath: '/drives' }
  }
  return {}
}

function jumpToQuickFix(path?: string) {
  if (!path) return
  void router.push(path)
}

function requestCloseTaskDialog() {
  if (taskDialog.submitting) return
  if (isTaskDialogDirty.value) {
    taskDirtyConfirmOpen.value = true
    return
  }
  taskDialog.visible = false
}

function confirmDiscardTaskDialog() {
  taskDirtyConfirmOpen.value = false
  taskDirPicker.open = false
  taskDialog.visible = false
  taskDialogSnapshot.value = ''
}

const { confirm: confirmDialog } = useConfirmDialog()

const ACTION_TYPE_OPTIONS: { value: 'move' | 'rename'; label: string }[] = [
  { value: 'move', label: '移动到目标库' },
  { value: 'rename', label: '原地重命名' },
]

const VARIETY_EPISODE_MODE_OPTIONS: { value: '' | VarietyEpisodeMode; label: string }[] = [
  { value: '', label: '沿用全站默认' },
  { value: 'tmdb_season', label: 'TMDB 全季与特别篇精准对齐（推荐大综艺）' },
  { value: 'slot', label: '固定槽位编号（推荐综艺，按期号自动排开）' },
  { value: 'per_file', label: '每个文件顺延编号（E01、E02、E03…）' },
  { value: 'per_period', label: '同一期共用同一集号（多版本折叠）' },
]

const VARIETY_EXTRA_POLICY_OPTIONS: { value: '' | VarietyExtraPolicy; label: string }[] = [
  { value: '', label: '沿用全站默认' },
  { value: 'same_season', label: '同季保留（按集号或槽位留在当季）' },
  { value: 'season00', label: '独立归入特别篇目录（Season 00）' },
  { value: 'exclude', label: '跳过不整理（加更、花絮不入库）' },
]

function parseExtraKeywords(raw: string): string[] {
  const out: string[] = []
  const seen = new Set<string>()
  for (const part of String(raw || '').split(/[,，\r\n]+/)) {
    const cleaned = part.trim().slice(0, 64).trim()
    if (!cleaned) continue
    const key = cleaned.toLowerCase()
    if (seen.has(key)) continue
    seen.add(key)
    out.push(cleaned)
    if (out.length >= 50) break
  }
  return out
}

const VARIETY_MODE_DETAIL_MAP: Record<
  VarietyEpisodeMode,
  { badge: string; title: string; summary: string; example: string; tip: string }
> = {
  tmdb_season: {
    badge: '精准对齐',
    title: 'TMDB 全季与特别篇精准对齐（按播出日期 + 标题 + 上下部）',
    summary:
      '自动拉取 TMDB 全季分集（含 Season 0 特别篇），按播出日期、期号、上下部与标题综合打分，精准归入特别篇（Season 00，如纯享/加更/先导）与正片季绝对集号，不再把衍生版与正片混编错号；把握不足时自动转「待确认」方便人工核对。普通电视剧完全不受影响。',
    example: '2026-10-10 第1期上 → Season 04/S04E01 · 2026-10-10 第1期上纯享 → Season 00/S00E134',
    tip: '适合《现在就出发》等在 TMDB 上维护了完整 Season 0 特别篇与正片分集表的国产综艺。',
  },
  slot: {
    badge: '推荐综艺',
    title: '固定槽位编号（期号 × 100 + 档位）',
    summary:
      '同一期的上/中/下、沉浸版、抢先/抢鲜版、加更版、纯享/花絮各自落入固定 4 位集号，乱序入库或事后补发也不会错位；生成简介文件时会自动用真实期号拉取 TMDB 简介与剧照并锁定简介，防止被媒体库覆盖。普通电视剧完全不受影响。',
    example: '第3期上 → S01E0301 · 第3期中 → S01E0305 · 第3期下 → S01E0310 · 抢鲜版 → S01E0330 · 加更版 → S01E0340 · 先导片 → S01E0001',
    tip: '建议同时保持「文件名输出第N期」开启，便于媒体库刮削与存量重编准确识别真实期号。',
  },
  per_file: {
    badge: '独立集号',
    title: '每个文件顺延编号（S01E01、E02、E03…）',
    summary:
      '同季每个视频文件（含上/下、加更、花絮）按入库顺序各占一个连续集号，保证媒体库里独立展示不折叠；但若先入第 3 期后补第 2 期或事后补发加更，后续集号会顺延错位并与 TMDB 集数对不上（超过季总集数时将没有简介）。',
    example: '第1期上 → S01E01 · 第1期下 → S01E02 · 第1期加更 → S01E03 · 第2期上 → S01E04',
    tip: '适合习惯老版连续集号且基本按播出顺序单次入库的用户；新追更综艺更推荐「固定槽位编号」。',
  },
  per_period: {
    badge: '默认兼容',
    title: '同一期共用同一集号（多版本折叠）',
    summary:
      '同一期的上/下、沉浸版、加更版等共用同一个期号（如都编成 S01E03），能直接对应 TMDB 第 3 集；但 Emby 默认会把相同集号的多个文件折叠成「多版本下拉框」而非列表里的独立卡片，若不含区分词还可能同名冲突。',
    example: '第3期上 / 第3期下 / 第3期加更版 → 全部编为 S01E03（在 Emby 内折叠为一个条目）',
    tip: '适合仅保留每期单文件正片，或明确希望媒体库将多版本合并为单一集卡片的场景。',
  },
}

const globalEpisodeMode = ref<VarietyEpisodeMode>('per_period')

const VARIETY_MODE_SHORT_LABEL: Record<VarietyEpisodeMode, string> = {
  tmdb_season: '精准对齐',
  slot: '固定槽位',
  per_file: '顺延编号',
  per_period: '每期同号',
}

const selectedTaskVarietyModeDetail = computed(() => {
  const chosen = taskDialog.form.variety_episode_mode
  const effective: VarietyEpisodeMode = chosen || globalEpisodeMode.value || 'per_period'
  const base = VARIETY_MODE_DETAIL_MAP[effective]
  return {
    isInherit: !chosen,
    effective,
    effectiveLabel: VARIETY_MODE_SHORT_LABEL[effective] || effective,
    ...base,
  }
})

// 任务级片名纠正：可视化行编辑 <-> 兼容后端的 words_replace 字符串
type TaskIdentifyRuleType = 'replace' | 'ignore' | 'regex_replace'
interface TaskIdentifyRuleRow {
  rule_type: TaskIdentifyRuleType
  pattern: string
  replacement: string
}

const taskWordRows = ref<TaskIdentifyRuleRow[]>([])
const taskWordsRawMode = ref(false)
const taskWordsRawNotice = ref('')

function parseTaskWordsReplaceForEditor(raw: string): {
  rows: TaskIdentifyRuleRow[]
  rawMode: boolean
  notice: string
} {
  const text = String(raw || '').trim()
  if (!text) return { rows: [], rawMode: false, notice: '' }
  if (text.startsWith('[') || text.startsWith('{')) {
    try {
      const parsed = JSON.parse(text)
      const list = Array.isArray(parsed) ? parsed : [parsed]
      const rows: TaskIdentifyRuleRow[] = []
      let unsupported = false
      for (const item of list) {
        if (!item || typeof item !== 'object') {
          unsupported = true
          break
        }
        const rawType = String((item as Record<string, unknown>).rule_type || 'replace').trim().toLowerCase()
        if (rawType !== 'replace' && rawType !== 'ignore' && rawType !== 'regex_replace') {
          unsupported = true
          break
        }
        const pattern = String((item as Record<string, unknown>).pattern ?? '')
        const replacement = rawType === 'ignore'
          ? ''
          : String((item as Record<string, unknown>).replacement ?? (item as Record<string, unknown>).replace ?? '')
        rows.push({
          rule_type: rawType,
          pattern,
          replacement,
        })
      }
      if (!unsupported) return { rows, rawMode: false, notice: '' }
    } catch {
      // fall through to raw mode to preserve user's existing text without silent data loss
    }
  }
  return {
    rows: [],
    rawMode: true,
    notice: '检测到已有旧格式或自定义文本规则，已自动展开「直接编辑规则原文」以完整保留原配置。',
  }
}

function serializeTaskWordRows(rows: TaskIdentifyRuleRow[]): string {
  const cleaned = rows
    .filter((row) => row.pattern.trim().length > 0)
    .map((row) =>
      row.rule_type === 'ignore'
        ? { rule_type: 'ignore', pattern: row.pattern }
        : { rule_type: row.rule_type, pattern: row.pattern, replacement: row.replacement },
    )
  return cleaned.length ? JSON.stringify(cleaned) : ''
}

function syncTaskWordsFromRows() {
  taskDialog.form.words_replace = serializeTaskWordRows(taskWordRows.value)
}

function addTaskWordRow() {
  taskWordRows.value.push({ rule_type: 'replace', pattern: '', replacement: '' })
  syncTaskWordsFromRows()
}

function removeTaskWordRow(index: number) {
  taskWordRows.value.splice(index, 1)
  syncTaskWordsFromRows()
}

function updateTaskWordRowType(index: number, nextType: TaskIdentifyRuleType) {
  const row = taskWordRows.value[index]
  if (!row) return
  row.rule_type = nextType
  if (nextType === 'ignore') row.replacement = ''
  syncTaskWordsFromRows()
}

function toggleTaskWordsRawMode() {
  if (!taskWordsRawMode.value) {
    taskWordsRawNotice.value = ''
    taskWordsRawMode.value = true
    return
  }
  const parsed = parseTaskWordsReplaceForEditor(taskDialog.form.words_replace)
  if (parsed.rawMode) {
    toast.info('当前规则原文包含旧格式或非标准内容，暂无法转为逐行表格，已为你保留原文。')
    return
  }
  taskWordRows.value = parsed.rows
  taskWordsRawMode.value = false
  taskWordsRawNotice.value = ''
}

function taskWordPatternPlaceholder(ruleType: TaskIdentifyRuleType): string {
  if (ruleType === 'ignore') return '要删掉的词，如：广告水印'
  if (ruleType === 'regex_replace') return '匹配格式，如：\\[.+?\\]'
  return '原文字，如：WEB-DL'
}

const selectClass =
  'h-10 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 text-sm text-[hsl(var(--foreground))] focus:outline-none focus:ring-2 focus:ring-[hsl(var(--ring))]'

const tasks = ref<OrganizeTaskItem[]>([])
const sources = ref<MonitorSourceItem[]>([])
const tasksLoading = ref(false)
const taskKeyword = ref('')
const dramaQualityPolicy = ref<DramaQualityPolicyConfig | null>(null)
const aligningWashTasks = ref(false)

const dramaWashActive = computed(() => isDramaWashActive(dramaQualityPolicy.value))
const mismatchedWashTasks = computed(() =>
  dramaWashActive.value ? findMismatchedWashOrganizeTasks(tasks.value) : [],
)
const upgradeQualityTokenTasks = computed(() =>
  dramaWashActive.value ? findUpgradeTasksWithQualityTokens(tasks.value) : [],
)

async function loadDramaQualityPolicySafe() {
  if (!canRead.value) return
  try {
    dramaQualityPolicy.value = await fetchDramaQualityPolicy()
  } catch {
    // 静默忽略权限或网络抖动，避免刷屏弹窗
  }
}

async function handleAlignWashTasks() {
  if (!canWrite.value || aligningWashTasks.value || !mismatchedWashTasks.value.length) return
  aligningWashTasks.value = true
  try {
    const targets = [...mismatchedWashTasks.value]
    await Promise.all(targets.map((t) => updateOrganizeTask(t.id, buildUpgradeAlignPayload(t))))
    await loadTasks()
    toast.success(`已将 ${targets.length} 个监控整理任务一键升级为智能洗版`)
  } catch (error) {
    toast.error(extractErrorMessage(error, '一键升级智能洗版失败'))
  } finally {
    aligningWashTasks.value = false
  }
}

const applyConfirmModal = reactive({
  open: false,
  submitting: false,
  task: null as OrganizeTaskItem | null,
})

const applyConfirmNeedsReplaceWarn = computed(() => {
  const row = applyConfirmModal.task
  if (!row) return false
  return !row.last_run_at && row.conflict_policy === 'replace'
})

const TmdbEpisodeGroupSelect = defineAsyncComponent(() =>
  import('../drama/createTask/TmdbAndNamingSection.vue').then(m => m.TmdbEpisodeGroupSelect),
)
type WorkOrder = { mode: EpisodeOrder['episode_order_mode']; group_id: string | null; group_name?: string }
type WorkOrders = Record<string, WorkOrder>
const groupLookupId = ref('')
const orderLabels = { aired: '默认播出顺序', dvd: 'DVD 顺序', absolute: '绝对集数', episode_group: '专属剧集组' }
const defaultOrder: EpisodeOrder = { episode_order_mode: 'aired', tmdb_episode_group_id: null }

const taskDialog = reactive({
  visible: false,
  submitting: false,
  isEdit: false,
  id: 0,
  sourceForm: {
    source_type: 'account' as MonitorSourceType,
    account_name: '',
    dir_path: '',
    recursive: true,
    poll_seconds: 600,
    monitor_mode: 'auto' as MonitorMode,
    settle_scans: 0,
    exclude_keywords: '',
  },
  form: {
    name: '',
    source_id: null as number | null,
    target_root: '',
    mode: 'apply' as 'dry_run' | 'apply',
    conflict_policy: 'redundant' as MonitorConflictPolicy,
    redundant_root: '/冗余',
    redundant_layout: 'month' as 'month' | 'task' | 'flat',
    redundant_keep_days: 0,
    redundant_on_dedupe: false,
    wash_resolution_order: ['2160p', '1080p', '720p', '480p'] as string[],
    wash_source_order: ['remux', 'bluray', 'webdl', 'webrip', 'hdtv'] as string[],
    wash_prefer_tags: ['dv', 'hdr', 'hevc'] as string[],
    wash_prefer_keywords_text: '',
    wash_exclude_keywords_text: 'tc,ts,cam,hdcam,抢先版,枪版',
    wash_reject_excluded: false,
    wash_size_preference: 'larger' as 'larger' | 'smaller',
    wash_min_size_mb: 0,
    wash_max_size_mb: 0,
    action_type: 'move' as 'move' | 'rename',
    media_type: 'auto' as 'auto' | 'movie' | 'tv',
    episodeOrder: { ...defaultOrder },
    workOrders: {} as WorkOrders,
    dir_layout: 'auto' as MonitorDirLayout,
    clean_empty_dirs: false,
    dedupe_policy: 'off' as MonitorDedupePolicy,
    move_sidecars: false,
    sidecar_exts: '',
    post_actions: ['strm', 'refresh'] as MonitorPostAction[],
    no_new_dirs: false,
    use_tmdb: true,
    max_works_per_run: 0,
    movie_dir_template: '',
    tv_dir_template: '',
    season_folder_template: '',
    movie_rename_template: '',
    tv_rename_template: '',
    ai_enabled: true,
    period_tag: true,
    variety_episode_mode: '' as '' | VarietyEpisodeMode,
    variety_extra_policy: '' as '' | VarietyExtraPolicy,
    variety_extra_keywords_text: '',
    exclude_keywords_text: '',
    tmdb_season_skip_unmatched: false,
    words_replace: '',
    enabled: true,
  },
})

watch(() => taskDialog.visible, async (visible, _, onCleanup) => {
  if (!visible) return
  let active = true
  onCleanup(() => { active = false })
  const config = await fetchTMDBConfig().catch(() => null)
  if (active) tmdbConfig.value = config
})

const lookupId = computed(() => {
  const id = Number(groupLookupId.value)
  return taskDialog.form.media_type === 'tv' && Number.isSafeInteger(id) && id > 0 ? id : 0
})
const perWork = computed(() => Boolean(taskDialog.form.workOrders[lookupId.value]))
const selectedOrder = computed<EpisodeOrder>({
  get() {
    const entry = taskDialog.form.workOrders[lookupId.value]
    return entry ? { episode_order_mode: entry.mode, tmdb_episode_group_id: entry.group_id ?? null } : taskDialog.form.episodeOrder
  },
  set(order) {
    if (perWork.value && lookupId.value) {
      taskDialog.form.workOrders[lookupId.value] = { mode: order.episode_order_mode, group_id: order.tmdb_episode_group_id }
    } else taskDialog.form.episodeOrder = order
  },
})

watch(lookupId, (id, previous) => {
  if (!taskDialog.visible || taskDialog.form.workOrders[id]) return
  if (previous && !taskDialog.form.workOrders[previous] && taskDialog.form.episodeOrder.episode_order_mode === 'episode_group') {
    taskDialog.form.episodeOrder = { ...defaultOrder }
  }
}, { flush: 'sync' })

function toggleWorkOrder() {
  const id = lookupId.value
  if (!id) return
  if (perWork.value) {
    delete taskDialog.form.workOrders[id]
  } else {
    const order = taskDialog.form.episodeOrder
    taskDialog.form.workOrders[id] = { mode: order.episode_order_mode, group_id: order.tmdb_episode_group_id }
    if (order.episode_order_mode === 'episode_group') taskDialog.form.episodeOrder = { ...defaultOrder }
  }
}

const isLocalSourceForm = computed(() => taskDialog.sourceForm.source_type === 'local')
const isOfflineSourceForm = computed(() => taskDialog.sourceForm.source_type === 'offline')
const monitorAccountWarning = computed(() => {
  if (isLocalSourceForm.value) return ''
  const name = taskDialog.sourceForm.account_name.trim()
  if (!name) return ''
  const account = driveAccounts.value?.find(acc => acc.name === name)
  if (!account) return canReadDriveAccounts.value ? '该网盘账号不可用，请改选其他账号。' : ''
  const reason = monitorAccountRestriction(account)
  if (reason) return `「${name}」${reason}，请改选其他账号。`
  if (isOfflineSourceForm.value && !offlineCapableDriveAccounts.value.includes(account)) {
    return '该网盘不支持离线下载，请改选其他账号。'
  }
  return ''
})
const isInline115NormalDrive = computed(() => {
  if (taskDialog.sourceForm.source_type !== 'account') return false
  const acc = (driveAccounts.value || []).find((a) => a.name === taskDialog.sourceForm.account_name)
  if (!acc || String(acc.drive_type || '').toLowerCase() !== '115') return false
  return !isCloud115OfflineDir(taskDialog.sourceForm.dir_path)
})
const showRedundantPanel = computed(
  () => taskDialog.form.conflict_policy === 'redundant' || taskDialog.form.conflict_policy === 'upgrade',
)
const redundantSettings = ref<RedundantAccountSettingsResult | null>(null)
const selectedAccountRedundantOverride = computed(() => {
  const cfg = redundantSettings.value
  if (!cfg || !cfg.custom_enabled) return null
  if (taskDialog.sourceForm.source_type === 'local') return null
  const accName = String(taskDialog.sourceForm.account_name || '').trim()
  if (!accName) return null
  const acc = (driveAccounts.value || []).find((a) => String(a.name || '').trim() === accName)
  if (!acc) return null
  const customRoot = String(cfg.accounts?.[String(acc.id)] || '').trim()
  if (!customRoot) return null
  return {
    accountId: acc.id,
    accountName: accName,
    customRoot,
  }
})

async function loadRedundantSettingsSafe() {
  try {
    redundantSettings.value = await fetchRedundantSettings()
  } catch {
    // 静默忽略权限或网络抖动，避免影响整理任务表单主流程
  }
}
const showWashRulesPanel = computed(
  () => taskDialog.form.conflict_policy === 'upgrade',
)

const WASH_RESOLUTION_LABELS: Record<string, string> = {
  '2160p': '2160p / 4K',
  '1080p': '1080p',
  '720p': '720p',
  '480p': '480p',
}
const WASH_SOURCE_LABELS: Record<string, string> = {
  remux: 'Remux',
  bluray: 'BluRay',
  webdl: 'WEB-DL',
  webrip: 'WEBRip',
  hdtv: 'HDTV',
}
const WASH_PREFER_TAG_OPTIONS: Array<{ key: string; label: string }> = [
  { key: 'dv', label: '杜比视界 DV' },
  { key: 'hdr', label: 'HDR / HDR10+' },
  { key: 'hevc', label: 'HEVC / H.265' },
  { key: '60fps', label: '60fps 高帧' },
  { key: 'atmos', label: '全景声 Atmos' },
  { key: 'cn_sub', label: '中字 / 特效字幕' },
]

function moveWashOrderItem(listKey: 'wash_resolution_order' | 'wash_source_order', index: number, delta: -1 | 1) {
  const arr = [...taskDialog.form[listKey]]
  const target = index + delta
  if (target < 0 || target >= arr.length) return
  const [item] = arr.splice(index, 1)
  arr.splice(target, 0, item)
  taskDialog.form[listKey] = arr
}

function toggleWashPreferTag(tagKey: string) {
  const cur = new Set(taskDialog.form.wash_prefer_tags)
  if (cur.has(tagKey)) cur.delete(tagKey)
  else cur.add(tagKey)
  taskDialog.form.wash_prefer_tags = WASH_PREFER_TAG_OPTIONS.map((o) => o.key).filter((k) => cur.has(k))
}

function applyWashPreset(preset: '4k_quality' | 'balanced' | 'compact_1080p') {
  if (preset === '4k_quality') {
    taskDialog.form.wash_resolution_order = ['2160p', '1080p', '720p', '480p']
    taskDialog.form.wash_source_order = ['remux', 'bluray', 'webdl', 'webrip', 'hdtv']
    taskDialog.form.wash_prefer_tags = ['dv', 'hdr', 'atmos', 'hevc', '60fps']
    taskDialog.form.wash_size_preference = 'larger'
    taskDialog.form.wash_min_size_mb = 0
    taskDialog.form.wash_max_size_mb = 0
    taskDialog.form.wash_reject_excluded = true
  } else if (preset === 'compact_1080p') {
    taskDialog.form.wash_resolution_order = ['1080p', '2160p', '720p', '480p']
    taskDialog.form.wash_source_order = ['webdl', 'webrip', 'bluray', 'hdtv', 'remux']
    taskDialog.form.wash_prefer_tags = ['hevc', 'cn_sub']
    taskDialog.form.wash_size_preference = 'smaller'
    taskDialog.form.wash_min_size_mb = 100
    taskDialog.form.wash_max_size_mb = 8192
    taskDialog.form.wash_reject_excluded = true
  } else {
    taskDialog.form.wash_resolution_order = ['2160p', '1080p', '720p', '480p']
    taskDialog.form.wash_source_order = ['remux', 'bluray', 'webdl', 'webrip', 'hdtv']
    taskDialog.form.wash_prefer_tags = ['dv', 'hdr', 'hevc']
    taskDialog.form.wash_size_preference = 'larger'
    taskDialog.form.wash_min_size_mb = 0
    taskDialog.form.wash_max_size_mb = 0
    taskDialog.form.wash_reject_excluded = false
  }
}

function buildWashRulesPayload(): MonitorWashRules {
  const splitCsv = (raw: string) =>
    String(raw || '')
      .split(/[\r\n,，;；]+/)
      .map((s) => s.trim())
      .filter(Boolean)
  return {
    resolution_order: [...taskDialog.form.wash_resolution_order],
    source_order: [...taskDialog.form.wash_source_order],
    prefer_tags: [...taskDialog.form.wash_prefer_tags],
    prefer_keywords: splitCsv(taskDialog.form.wash_prefer_keywords_text),
    exclude_keywords: splitCsv(taskDialog.form.wash_exclude_keywords_text),
    reject_excluded: Boolean(taskDialog.form.wash_reject_excluded),
    size_preference: taskDialog.form.wash_size_preference,
    min_size_mb: Math.max(0, Math.round(Number(taskDialog.form.wash_min_size_mb) || 0)),
    max_size_mb: Math.max(0, Math.round(Number(taskDialog.form.wash_max_size_mb) || 0)),
  }
}
const boundSourceSharedCount = computed(() => {
  if (!taskDialog.isEdit || !taskDialog.form.source_id) return 0
  return tasks.value.filter((t) => t.source_id === taskDialog.form.source_id).length
})

function selectInlineSourceType(nextType: MonitorSourceType) {
  taskDialog.sourceForm.source_type = nextType
  if (nextType === 'offline') {
    // 切换至离线磁力目录时自动踢掉不支持离线的网盘（如夸克），切到首个支持离线的账号
    const currentValid = offlineCapableDriveAccounts.value.some(
      (acc) => acc.name === taskDialog.sourceForm.account_name,
    )
    if (!currentValid) {
      taskDialog.sourceForm.account_name = offlineCapableDriveAccounts.value[0]?.name || ''
    }
    if (!taskDialog.sourceForm.poll_seconds || taskDialog.sourceForm.poll_seconds === 600) {
      taskDialog.sourceForm.poll_seconds = 300
    }
    if (!taskDialog.sourceForm.settle_scans || taskDialog.sourceForm.settle_scans <= 0) {
      taskDialog.sourceForm.settle_scans = 2
    }
    if (!taskDialog.sourceForm.exclude_keywords.trim()) {
      taskDialog.sourceForm.exclude_keywords = OFFLINE_DEFAULT_EXCLUDES
    }
  } else if (nextType === 'account' && !taskDialog.sourceForm.account_name && availableDriveAccounts.value[0]?.name) {
    taskDialog.sourceForm.account_name = availableDriveAccounts.value[0].name
  }
}

const scanDialog = reactive({
  visible: false,
  loading: false,
  sourceName: '',
  tab: 'new' as 'new' | 'changed',
  result: null as ScanPreviewResult | null,
})

function sourceById(sourceId: number): MonitorSourceItem | undefined {
  return sources.value.find((item) => item.id === sourceId)
}

function sourceTypeLabel(src?: MonitorSourceItem): string {
  if (!src) return ''
  if (src.source_type === 'local') return '本地'
  if (src.source_type === 'offline') return '离线'
  return '网盘'
}

async function handleScanTaskSource(row: OrganizeTaskItem) {
  const src = sourceById(row.source_id)
  scanDialog.visible = true
  scanDialog.loading = true
  scanDialog.tab = 'new'
  scanDialog.sourceName = src ? `${row.name}（${src.dir_path}）` : row.name
  scanDialog.result = null
  try {
    const result = await scanMonitorSource(row.source_id)
    scanDialog.result = result
    if (result.truncated) {
      toast.info(
        `扫描触及目录上限（${result.max_walk_dirs ?? 2000}），目录 ${result.dirs_scanned} 个 / 文件 ${result.scanned_files} 个`,
      )
    } else {
      toast.success(`扫描完成：文件 ${result.scanned_files} 个 / 新增 ${result.new_files.length} 个`)
    }
    await loadSources()
  } catch (error) {
    toast.error(extractErrorMessage(error, '扫描监控目录失败'))
  } finally {
    scanDialog.loading = false
  }
}

/** 原地重命名不改目录：目标库 / 目录布局 / 目录模板 / 清理空目录 全部置灰 */
const isRename = computed(() => taskDialog.form.action_type === 'rename')
const showOrganizeNamingOverride = ref(false)
const hasOrganizeNamingOverride = computed(() =>
  Boolean(
    taskDialog.form.variety_episode_mode
    || taskDialog.form.variety_extra_policy
    || taskDialog.form.variety_extra_keywords_text.trim()
    || taskDialog.form.exclude_keywords_text.trim()
    || taskDialog.form.tmdb_season_skip_unmatched
    || taskDialog.form.movie_dir_template.trim()
    || taskDialog.form.tv_dir_template.trim()
    || taskDialog.form.season_folder_template.trim()
    || taskDialog.form.movie_rename_template.trim()
    || taskDialog.form.tv_rename_template.trim()
    || taskDialog.form.words_replace.trim(),
  ),
)

const runDrawer = reactive({
  visible: false,
  taskId: 0,
  taskName: '',
  selectedRunId: null as number | null,
})

function sourceName(sourceId: number) {
  return sources.value.find((item) => item.id === sourceId)?.name || `#${sourceId}`
}

const taskStorageFilter = ref<string>('all')

const storageFilterOptions = computed(() => {
  const opts: { key: string; label: string }[] = [{ key: 'all', label: '全部存储' }]
  let hasLocal = false
  const accountNames = new Set<string>()
  for (const row of tasks.value) {
    const src = sourceById(row.source_id)
    if (!src) continue
    if (src.source_type === 'local') hasLocal = true
    else if (src.account_name) accountNames.add(src.account_name)
  }
  for (const acc of availableDriveAccounts.value) {
    if (acc.name) accountNames.add(acc.name)
  }
  if (hasLocal) opts.push({ key: '__LOCAL__', label: '本地目录' })
  for (const name of accountNames) {
    opts.push({ key: name, label: name })
  }
  return opts
})

const filteredTasks = computed(() => {
  const keyword = taskKeyword.value.trim().toLowerCase()
  return tasks.value.filter((row) => {
    const src = sourceById(row.source_id)
    if (taskStorageFilter.value !== 'all') {
      if (taskStorageFilter.value === '__LOCAL__') {
        if (!src || src.source_type !== 'local') return false
      } else {
        if (!src || src.source_type === 'local' || src.account_name !== taskStorageFilter.value) return false
      }
    }
    if (!keyword) return true
    return [row.name, row.target_root, src?.name || '#' + row.source_id, src?.dir_path, src?.source_path, src?.watch_path].some((item) =>
      String(item || '').toLowerCase().includes(keyword),
    )
  })
})

async function loadSources() {
  try {
    sources.value = await fetchMonitorSources()
  } catch (error) {
    toast.error(extractErrorMessage(error, '加载监控源失败'))
  }
}

async function loadTasks(manual = false) {
  tasksLoading.value = true
  try {
    tasks.value = await fetchOrganizeTasks()
    if (manual === true) toast.success('已刷新')
  } catch (error) {
    toast.error(extractErrorMessage(error, '加载整理任务失败'))
  } finally {
    tasksLoading.value = false
  }
}

function getAccountDefaultDirs(accountName: string): { transferDir: string; libraryRoot: string } {
  const clean = String(accountName || '').trim()
  if (!clean) return { transferDir: '', libraryRoot: '' }
  const acc = (driveAccounts.value || []).find((a) => a.name === clean)
  const cfg = (acc?.config || {}) as Record<string, any>
  return {
    transferDir: String(cfg.default_transfer_dir || '').trim(),
    libraryRoot: String(cfg.default_library_root || '').trim(),
  }
}

watch(
  () => taskDialog.sourceForm.account_name,
  (nextAcc, prevAcc) => {
    if (!taskDialog.visible || taskDialog.isEdit || taskDialog.sourceForm.source_type === 'local') return
    const prevDefaults = getAccountDefaultDirs(prevAcc || '')
    const nextDefaults = getAccountDefaultDirs(nextAcc || '')
    if ((!taskDialog.sourceForm.dir_path || taskDialog.sourceForm.dir_path === prevDefaults.transferDir) && nextDefaults.transferDir) {
      taskDialog.sourceForm.dir_path = nextDefaults.transferDir
    }
    if ((!taskDialog.form.target_root || taskDialog.form.target_root === prevDefaults.libraryRoot) && nextDefaults.libraryRoot) {
      taskDialog.form.target_root = nextDefaults.libraryRoot
    }
  },
)

watch(
  () => taskDialog.form.conflict_policy,
  (nextPol) => {
    taskDialog.form.dedupe_policy = nextPol === 'upgrade' ? 'keep_best' : 'off'
  },
)

function openTaskDialog(row?: OrganizeTaskItem & Partial<EpisodeOrder> & { work_episode_groups_json?: string | null }) {
  void loadRedundantSettingsSafe()
  taskDialog.isEdit = Boolean(row)
  taskDialog.id = row?.id || 0
  const boundSource = row ? sourceById(row.source_id) : undefined
  taskDialog.sourceForm.source_type =
    boundSource?.source_type === 'local'
      ? 'local'
      : boundSource?.source_type === 'offline'
        ? 'offline'
        : 'account'
  const initAccName = boundSource?.account_name || (row ? '' : String(availableDriveAccounts.value[0]?.name || ''))
  const accDefaults = !row && taskDialog.sourceForm.source_type !== 'local'
    ? getAccountDefaultDirs(initAccName)
    : { transferDir: '', libraryRoot: '' }
  taskDialog.sourceForm.account_name = initAccName
  taskDialog.sourceForm.dir_path = boundSource?.dir_path || accDefaults.transferDir || ''
  taskDialog.sourceForm.recursive = boundSource ? Boolean(boundSource.recursive) : true
  taskDialog.sourceForm.poll_seconds = boundSource ? Number(boundSource.poll_seconds) : 600
  taskDialog.sourceForm.monitor_mode = (boundSource?.monitor_mode as MonitorMode) || 'auto'
  taskDialog.sourceForm.settle_scans = boundSource ? Number(boundSource.settle_scans ?? 0) : 0
  taskDialog.sourceForm.exclude_keywords = boundSource?.exclude_keywords || ''

  taskDialog.form.name = row?.name || ''
  taskDialog.form.source_id = row?.source_id ?? null
  taskDialog.form.target_root = row?.target_root || accDefaults.libraryRoot || ''
  taskDialog.form.mode = 'apply'
  taskDialog.form.conflict_policy = row
    ? ((row.conflict_policy as MonitorConflictPolicy) || 'skip')
    : 'redundant'
  const rc = row?.redundant_config || {}
  taskDialog.form.redundant_root = String(rc.root || '/冗余')
  taskDialog.form.redundant_layout = (rc.layout as 'month' | 'task' | 'flat') || 'month'
  taskDialog.form.redundant_keep_days = Number(rc.keep_days || 0)
  taskDialog.form.redundant_on_dedupe = Boolean(rc.redundant_on_dedupe)
  const wr = row?.wash_rules
  taskDialog.form.wash_resolution_order = Array.isArray(wr?.resolution_order) && wr.resolution_order.length
    ? [...wr.resolution_order]
    : ['2160p', '1080p', '720p', '480p']
  taskDialog.form.wash_source_order = Array.isArray(wr?.source_order) && wr.source_order.length
    ? [...wr.source_order]
    : ['remux', 'bluray', 'webdl', 'webrip', 'hdtv']
  taskDialog.form.wash_prefer_tags = Array.isArray(wr?.prefer_tags)
    ? [...wr.prefer_tags]
    : ['dv', 'hdr', 'hevc']
  taskDialog.form.wash_prefer_keywords_text = Array.isArray(wr?.prefer_keywords)
    ? wr.prefer_keywords.join(',')
    : ''
  taskDialog.form.wash_exclude_keywords_text = Array.isArray(wr?.exclude_keywords)
    ? wr.exclude_keywords.join(',')
    : 'tc,ts,cam,hdcam,抢先版,枪版'
  taskDialog.form.wash_reject_excluded = Boolean(wr?.reject_excluded)
  taskDialog.form.wash_size_preference = wr?.size_preference === 'smaller' ? 'smaller' : 'larger'
  taskDialog.form.wash_min_size_mb = Number(wr?.min_size_mb || 0)
  taskDialog.form.wash_max_size_mb = Number(wr?.max_size_mb || 0)
  taskDialog.form.action_type = row?.action_type === 'rename' ? 'rename' : 'move'
  taskDialog.form.media_type = (row?.media_type as 'auto' | 'movie' | 'tv') || 'auto'
  taskDialog.form.dir_layout = normalizeDirLayout(row?.dir_layout)
  taskDialog.form.clean_empty_dirs = Boolean(row?.clean_empty_dirs)
  taskDialog.form.dedupe_policy = taskDialog.form.conflict_policy === 'upgrade' ? 'keep_best' : 'off'
  taskDialog.form.move_sidecars = Boolean(row?.move_sidecars)
  taskDialog.form.sidecar_exts = row?.sidecar_exts || ''
  taskDialog.form.post_actions = row
    ? normalizePostActions(row.post_actions)
    : ['strm', 'refresh']
  taskDialog.form.no_new_dirs = Boolean(row?.no_new_dirs)
  groupLookupId.value = ''
  try {
    taskDialog.form.workOrders = row?.work_episode_groups_json ? JSON.parse(row.work_episode_groups_json) ?? {} : {}
  } catch {
    toast.error('无法读取已保存的剧集组，请刷新后重试')
    return
  }
  taskDialog.form.episodeOrder = {
    episode_order_mode: row?.episode_order_mode ?? 'aired',
    tmdb_episode_group_id: row?.episode_order_mode === 'episode_group' ? row.tmdb_episode_group_id ?? null : null,
  }
  taskDialog.form.use_tmdb = row ? Boolean(row.use_tmdb) : true
  taskDialog.form.max_works_per_run = row ? Number(row.max_works_per_run) : 0
  taskDialog.form.movie_dir_template = row?.movie_dir_template || ''
  taskDialog.form.tv_dir_template = row?.tv_dir_template || ''
  taskDialog.form.season_folder_template = row?.season_folder_template || ''
  taskDialog.form.movie_rename_template = row?.movie_rename_template || ''
  taskDialog.form.tv_rename_template = row?.tv_rename_template || ''
  taskDialog.form.ai_enabled = row ? Boolean(row.ai_enabled) : true
  taskDialog.form.period_tag = row ? Boolean(row.period_tag) : true
  taskDialog.form.variety_episode_mode = (row?.variety_episode_mode as VarietyEpisodeMode) || ''
  taskDialog.form.variety_extra_policy = (row?.variety_extra_policy as VarietyExtraPolicy) || ''
  taskDialog.form.variety_extra_keywords_text = Array.isArray(row?.variety_extra_keywords)
    ? row.variety_extra_keywords.join(',')
    : ''
  taskDialog.form.exclude_keywords_text = Array.isArray(row?.exclude_keywords)
    ? row.exclude_keywords.join(', ')
    : ''
  taskDialog.form.tmdb_season_skip_unmatched = Boolean(row?.tmdb_season_skip_unmatched)
  taskDialog.form.words_replace = row?.words_replace || ''
  const parsedWords = parseTaskWordsReplaceForEditor(taskDialog.form.words_replace)
  taskWordRows.value = parsedWords.rows
  taskWordsRawMode.value = parsedWords.rawMode
  taskWordsRawNotice.value = parsedWords.notice
  taskDialog.form.enabled = row ? Boolean(row.enabled) : true
  showOrganizeNamingOverride.value = hasOrganizeNamingOverride.value
  activeScenarioPreset.value = ''
  taskDialogError.value = null
  taskDirtyConfirmOpen.value = false
  taskDialog.visible = true
  taskDialogSnapshot.value = serializeTaskDialog()
}

async function submitTask() {
  const form = taskDialog.form
  const sform = taskDialog.sourceForm
  if (monitorAccountWarning.value) {
    toast.info(monitorAccountWarning.value)
    return
  }
  if (!form.name.trim()) {
    toast.error('请填写任务名称')
    return
  }

  let resolvedSourceId = form.source_id ? Number(form.source_id) : 0
  let createdInlineSourceId = 0

  if (!isLocalSourceForm.value && !sform.account_name.trim()) {
    toast.error('请选择或填写监控来源的网盘账号')
    return
  }
  if (!sform.dir_path.trim()) {
    toast.error(isLocalSourceForm.value ? '请填写本地监控绝对路径' : '请填写要监控的源目录')
    return
  }
  if (isLocalSourceForm.value && !sform.dir_path.trim().startsWith('/')) {
    toast.error('本地监控目录必须是容器内绝对路径（以 / 开头）')
    return
  }

  taskDialog.submitting = true
  taskDialogError.value = null
  try {
    const existingSource = taskDialog.isEdit && resolvedSourceId > 0 ? sourceById(resolvedSourceId) : undefined
    const editingTask = taskDialog.isEdit ? tasks.value.find((t) => t.id === taskDialog.id) : undefined
    const hasOtherEnabledSibling =
      resolvedSourceId > 0 &&
      tasks.value.some((t) => t.source_id === resolvedSourceId && t.id !== taskDialog.id && t.enabled)
    const baseSourceFields = {
      name: (taskDialog.isEdit && existingSource?.name)
        ? String(existingSource.name)
        : `${form.name.trim()}（监控源）`,
      source_type: sform.source_type,
      dir_path: sform.dir_path.trim(),
      recursive: Boolean(sform.recursive),
      poll_seconds: Number(sform.poll_seconds) || 0,
      monitor_mode: (sform.monitor_mode || 'auto') as MonitorMode,
      settle_scans: Math.max(0, Number(sform.settle_scans) || 0),
      exclude_keywords: sform.exclude_keywords.trim() || null,
      enabled: Boolean(form.enabled) || hasOtherEnabledSibling,
      ...(!isLocalSourceForm.value ? { account_name: sform.account_name.trim() } : {}),
    }
    if (taskDialog.isEdit && resolvedSourceId > 0) {
      const updatePayload: Partial<MonitorSourcePayload> = {
        ...baseSourceFields,
        ...(existingSource !== undefined ? { video_exts: existingSource.video_exts ?? null } : {}),
      }
      await updateMonitorSource(resolvedSourceId, updatePayload)
    } else {
      const createPayload: MonitorSourcePayload = {
        ...baseSourceFields,
        video_exts: null,
      }
      const createdSource = await createMonitorSource(createPayload)
      resolvedSourceId = createdSource.id
      createdInlineSourceId = createdSource.id
    }

    const existingDedupeBy = editingTask?.redundant_config?.dedupe_by
    const preservedDedupeBy =
      Array.isArray(existingDedupeBy) && existingDedupeBy.length > 0
        ? [...existingDedupeBy]
        : ['target_name', 'size']

    // refresh_config 刻意不提交（后端 PATCH 用 exclude_unset，不传就保持原值）
    const payload: OrganizeTaskPayload & EpisodeOrder & { work_episode_groups_json: string | null } = {
      name: form.name.trim(),
      source_id: resolvedSourceId,
      target_root: form.target_root.trim(),
      mode: form.mode,
      conflict_policy: form.conflict_policy,
      redundant_config:
        form.conflict_policy === 'redundant' || form.conflict_policy === 'upgrade'
          ? {
              root: form.redundant_root.trim() || '/冗余',
              layout: form.redundant_layout,
              keep_days: Math.max(0, Number(form.redundant_keep_days) || 0),
              dedupe_by: preservedDedupeBy,
              redundant_on_dedupe: form.conflict_policy === 'upgrade',
            }
          : taskDialog.isEdit && editingTask?.redundant_config
            ? editingTask.redundant_config
            : null,
      wash_rules:
        form.conflict_policy === 'upgrade'
          ? buildWashRulesPayload()
          : taskDialog.isEdit && editingTask?.wash_rules
            ? editingTask.wash_rules
            : null,
      action_type: form.action_type,
      media_type: form.media_type,
      ...(form.media_type === 'movie' || !form.use_tmdb ? defaultOrder : form.episodeOrder),
      work_episode_groups_json: Object.keys(form.workOrders).length ? JSON.stringify(form.workOrders) : null,
      dir_layout: form.dir_layout,
      clean_empty_dirs: Boolean(form.clean_empty_dirs),
      dedupe_policy: form.conflict_policy === 'upgrade' ? 'keep_best' : 'off',
      move_sidecars: Boolean(form.move_sidecars),
      sidecar_exts: form.sidecar_exts.trim() || null,
      post_actions: [...form.post_actions],
      no_new_dirs: Boolean(form.no_new_dirs),
      use_tmdb: Boolean(form.use_tmdb),
      max_works_per_run: Number(form.max_works_per_run) || 0,
      movie_dir_template: form.movie_dir_template.trim() || null,
      tv_dir_template: form.tv_dir_template.trim() || null,
      season_folder_template: form.season_folder_template.trim() || null,
      movie_rename_template: form.movie_rename_template.trim() || null,
      tv_rename_template: form.tv_rename_template.trim() || null,
      ai_enabled: Boolean(form.ai_enabled),
      period_tag: Boolean(form.period_tag),
      variety_episode_mode: form.variety_episode_mode || null,
      variety_extra_policy: form.variety_extra_policy || null,
      variety_extra_keywords: parseExtraKeywords(form.variety_extra_keywords_text),
      exclude_keywords: parseExtraKeywords(form.exclude_keywords_text),
      tmdb_season_skip_unmatched: Boolean(form.tmdb_season_skip_unmatched),
      words_replace: form.words_replace.trim() || null,
      enabled: Boolean(form.enabled),
    }

    if (taskDialog.isEdit) {
      await updateOrganizeTask(taskDialog.id, payload)
      toast.success('监控与整理任务已更新')
    } else {
      await createOrganizeTask(payload)
      toast.success('监控与整理任务已创建')
    }
    taskDialog.visible = false
    await Promise.all([loadSources(), loadTasks()])
  } catch (error) {
    if (createdInlineSourceId > 0) {
      // 回滚刚新建但任务创建失败的监控源，避免留下孤立源
      await deleteMonitorSource(createdInlineSourceId).catch(() => {})
    }
    const errMsg = extractErrorMessage(error, '保存监控与整理任务失败')
    taskDialogError.value = { message: errMsg, ...resolveQuickFixForError(errMsg) }
    toast.error(errMsg)
  } finally {
    taskDialog.submitting = false
  }
}

async function toggleTask(row: OrganizeTaskItem, enabled: boolean) {
  try {
    await updateOrganizeTask(row.id, { enabled })
    row.enabled = enabled
    toast.success(enabled ? '已启用' : '已禁用')
  } catch (error) {
    toast.error(extractErrorMessage(error, '切换启用状态失败'))
    await loadTasks()
  }
}

async function handleCloneTask(row: OrganizeTaskItem) {
  try {
    const cloned = await cloneOrganizeTask(row.id)
    toast.success(`已克隆整理任务「${cloned.name}」（默认已停用）`)
    await loadTasks()
  } catch (error) {
    toast.error(extractErrorMessage(error, '克隆整理任务失败'))
  }
}

// v2.39.13: MP v2 图 2 风格多列可折叠目录卡片展开态集合（默认首行前 3 张展开，其余折叠）
const expandedCardIds = ref<Set<number>>(new Set())
function isCardExpanded(id: number, idx: number): boolean {
  if (expandedCardIds.value.size === 0 && idx < 3) return true
  return expandedCardIds.value.has(id)
}
function toggleCardExpanded(id: number, _idx: number) {
  const next = new Set(expandedCardIds.value)
  if (next.size === 0) {
    filteredTasks.value.slice(0, 3).forEach((t) => next.add(t.id))
  }
  if (next.has(id)) next.delete(id)
  else next.add(id)
  if (next.size === 0) next.add(-1) // 占位标记表示用户显式全部折叠
  expandedCardIds.value = next
}
const allCardsExpanded = computed(() => {
  if (!filteredTasks.value.length) return false
  return filteredTasks.value.every((t, idx) => isCardExpanded(t.id, idx))
})
function toggleAllCardsExpanded() {
  if (allCardsExpanded.value) {
    expandedCardIds.value = new Set([-1])
  } else {
    expandedCardIds.value = new Set(filteredTasks.value.map((t) => t.id))
  }
}

async function handleDeleteTask(row: OrganizeTaskItem) {
  const srcId = row.source_id
  const refCount = tasks.value.filter((t) => t.source_id === srcId && t.id !== row.id).length
  const orphanNote = srcId && refCount === 0
    ? '该目录对应的底层监控源无其他任务引用，将自动一并清理以防孤立后台轮询。'
    : '该任务的历史运行记录会一并删除。'
  const ok = await confirmDialog({
    title: '删除监控与整理目录',
    description: `确认删除「${row.name}」？${orphanNote}`,
    confirmText: '删除',
    variant: 'destructive',
  })
  if (!ok) return
  try {
    await deleteOrganizeTask(row.id)
    if (srcId && refCount === 0) {
      try {
        await deleteMonitorSource(srcId)
      } catch {
        // 忽略已被级联删除
      }
    }
    toast.success('目录配置已删除')
    await Promise.all([loadSources(), loadTasks()])
  } catch (error) {
    toast.error(extractErrorMessage(error, '删除整理任务失败'))
  }
}

function openRunDrawer(row: OrganizeTaskItem, selectRunId?: number | null) {
  runDrawer.taskId = row.id
  runDrawer.taskName = row.name
  runDrawer.selectedRunId = selectRunId ?? null
  runDrawer.visible = true
}

function closeRunDrawer() {
  runDrawer.visible = false
  runDrawer.selectedRunId = null
}

// v2.45.5: 监控源目录 / 目标根目录 可视化目录树选择器（支持云盘账号与本地目录）
const taskDirPicker = reactive({
  open: false,
  targetField: 'source_dir' as 'source_dir' | 'target_root',
  sourceKey: '',
  storageKind: 'cloud' as 'cloud' | 'local',
  localSources: [] as StorageSourceItem[],
  currentPath: '/',
  rootPath: '/',
  items: [] as StorageEntryItem[],
  loading: false,
  error: '',
  fromCache: true,
})

useModalLeaveGuard(isTaskDialogDirty, confirmDiscardTaskDialog)

const taskDirPickerBreadcrumbs = computed(() => {
  if (taskDirPicker.storageKind === 'local') {
    const root = taskDirPicker.rootPath.replace(/\/+$/, '') || '/'
    const cur = taskDirPicker.currentPath.replace(/\/+$/, '') || root
    const crumbs: Array<{ label: string; path: string }> = [{ label: root, path: root }]
    if (cur.startsWith(root) && cur.length > root.length) {
      const rest = cur.slice(root.length).replace(/^\/+/, '').split('/').filter(Boolean)
      let acc = root === '/' ? '' : root
      for (const seg of rest) {
        acc += `/${seg}`
        crumbs.push({ label: seg, path: acc })
      }
    }
    return crumbs
  }
  const clean = taskDirPicker.currentPath.replace(/^\/+|\/+$/g, '')
  const segs = clean ? clean.split('/').filter(Boolean) : []
  const crumbs: Array<{ label: string; path: string }> = [{ label: '根目录', path: '/' }]
  let acc = ''
  for (const seg of segs) {
    acc += `/${seg}`
    crumbs.push({ label: seg, path: acc })
  }
  return crumbs
})

function resolveTaskPickerContext(): { storageKind: 'cloud' | 'local'; accountName: string } {
  return {
    storageKind: taskDialog.sourceForm.source_type === 'local' ? 'local' : 'cloud',
    accountName: String(taskDialog.sourceForm.account_name || '').trim(),
  }
}

async function loadTaskDirPickerPath(path: string, refresh = false) {
  if (!taskDirPicker.sourceKey) return
  taskDirPicker.loading = true
  taskDirPicker.error = ''
  try {
    const res = await browseStorageDir({
      source_key: taskDirPicker.sourceKey,
      path: path || taskDirPicker.rootPath || '/',
      refresh,
      intent: 'dir_picker',
    })
    taskDirPicker.currentPath = res.path || path || taskDirPicker.rootPath || '/'
    taskDirPicker.items = (res.items || []).filter((it) => it.is_dir)
    taskDirPicker.fromCache = Boolean(res.from_cache)
  } catch (e: unknown) {
    const errAny = e as any
    const httpStatus = Number(errAny?.response?.status || 0)
    const errCode = String(errAny?.response?.data?.code || '')
    const isNotFound = httpStatus === 404 || /NOT_FOUND|DIR_NOT_FOUND|PATH_NOT_FOUND/i.test(errCode)
    const fallbackRoot = taskDirPicker.rootPath || '/'
    if (isNotFound && path && path !== fallbackRoot) {
      try {
        const rootRes = await browseStorageDir({
          source_key: taskDirPicker.sourceKey,
          path: fallbackRoot,
          refresh: false,
          intent: 'dir_picker',
        })
        taskDirPicker.currentPath = rootRes.path || fallbackRoot
        taskDirPicker.items = (rootRes.items || []).filter((it) => it.is_dir)
        taskDirPicker.fromCache = Boolean(rootRes.from_cache)
        taskDirPicker.error = `原目录「${path}」不存在，已回退至根目录`
        return
      } catch {
        // fall through
      }
    }
    taskDirPicker.error = extractErrorMessage(e, '读取目录失败')
    taskDirPicker.items = []
  } finally {
    taskDirPicker.loading = false
  }
}

async function switchTaskDirPickerLocalSource(sourceKey: string) {
  const matched = taskDirPicker.localSources.find((s) => s.source_key === sourceKey)
  if (!matched) return
  taskDirPicker.sourceKey = matched.source_key
  taskDirPicker.rootPath = matched.root_path || '/'
  await loadTaskDirPickerPath(taskDirPicker.rootPath, false)
}

async function openTaskDirPicker(field: 'source_dir' | 'target_root') {
  if (monitorAccountWarning.value) {
    toast.info(monitorAccountWarning.value)
    return
  }
  const ctx = resolveTaskPickerContext()
  if (ctx.storageKind === 'cloud' && !ctx.accountName) {
    toast.info('请先选择网盘账号，再打开目录选择器')
    return
  }
  taskDirPicker.targetField = field
  taskDirPicker.storageKind = ctx.storageKind
  taskDirPicker.open = true
  taskDirPicker.loading = true
  taskDirPicker.error = ''
  taskDirPicker.items = []
  taskDirPicker.localSources = []
  try {
    const allSources = await fetchStorageSources()
    const currentInput =
      field === 'source_dir'
        ? String(taskDialog.sourceForm.dir_path || '').trim()
        : String(taskDialog.form.target_root || '').trim()

    if (ctx.storageKind === 'local') {
      const locals = allSources.filter((s) => s.storage_kind === 'local')
      taskDirPicker.localSources = locals
      if (!locals.length) {
        taskDirPicker.sourceKey = ''
        taskDirPicker.error = '未检测到可用的本地媒体目录源，请检查容器挂载或直接手动输入路径'
        taskDirPicker.loading = false
        return
      }
      const matched =
        locals.find((s) => currentInput && s.root_path && currentInput.startsWith(s.root_path)) || locals[0]
      taskDirPicker.sourceKey = matched.source_key
      taskDirPicker.rootPath = matched.root_path || '/'
      await loadTaskDirPickerPath(currentInput || taskDirPicker.rootPath, false)
      return
    }

    const matchedCloud = allSources.find(
      (s) => s.storage_kind === 'cloud' && s.account_name === ctx.accountName,
    )
    if (!matchedCloud) {
      taskDirPicker.sourceKey = ''
      taskDirPicker.error = `未找到账号「${ctx.accountName}」的存储源，请确认该账号已启用并成功登录`
      taskDirPicker.loading = false
      return
    }
    taskDirPicker.sourceKey = matchedCloud.source_key
    taskDirPicker.rootPath = '/'
    await loadTaskDirPickerPath(currentInput || '/', false)
  } catch (e: unknown) {
    taskDirPicker.error = extractErrorMessage(e, '加载存储源失败')
    taskDirPicker.loading = false
  }
}

function confirmTaskDirPicker(chosen?: string) {
  const val = String(chosen ?? taskDirPicker.currentPath ?? '').trim()
  if (!val) return
  if (taskDirPicker.targetField === 'source_dir') {
    taskDialog.sourceForm.dir_path = val
  } else {
    taskDialog.form.target_root = val
  }
  taskDirPicker.open = false
}

async function handlePlan(row: OrganizeTaskItem) {
  try {
    const run = await planOrganizeTask(row.id)
    toast.success(`已开始试运行 #${run.id}（只出预演计划，不改动网盘文件）`)
    openRunDrawer(row, run.id)
  } catch (error) {
    toast.error(extractErrorMessage(error, '发起试运行失败'))
  }
}

function openApplyConfirm(row: OrganizeTaskItem) {
  applyConfirmModal.task = row
  applyConfirmModal.open = true
}

function closeApplyConfirm() {
  if (applyConfirmModal.submitting) return
  applyConfirmModal.open = false
  applyConfirmModal.task = null
}

async function confirmApplyNow() {
  const row = applyConfirmModal.task
  if (!row || applyConfirmModal.submitting) return
  applyConfirmModal.submitting = true
  try {
    const run = await applyOrganizeTask(row.id)
    applyConfirmModal.open = false
    applyConfirmModal.task = null
    toast.success(`已创建执行运行 #${run.id}，正在后台执行`)
    openRunDrawer(row, run.id)
  } catch (error) {
    toast.error(extractErrorMessage(error, '执行失败'))
  } finally {
    applyConfirmModal.submitting = false
  }
}

async function switchApplyToDryRun() {
  const row = applyConfirmModal.task
  if (!row || applyConfirmModal.submitting) return
  applyConfirmModal.open = false
  applyConfirmModal.task = null
  await handlePlan(row)
}

async function loadEpisodeMode() {
  try {
    const res = await fetchEpisodeMode()
    globalEpisodeMode.value = res.mode
  } catch {
    // 非阻断
  }
}

onMounted(async () => {
  await Promise.all([loadSources(), loadTasks(), loadEpisodeMode(), loadDramaQualityPolicySafe()])
})

function openCreateWithPreset(preset: {
  source_type: MonitorSourceType
  account_name?: string
  dir_path: string
  name?: string
}) {
  openTaskDialog()
  taskDialog.sourceForm.source_type = preset.source_type
  if (preset.source_type === 'local') {
    taskDialog.sourceForm.account_name = ''
    taskDialog.form.target_root = ''
  } else if (preset.account_name) {
    taskDialog.sourceForm.account_name = preset.account_name
    const d = getAccountDefaultDirs(preset.account_name)
    if (d.libraryRoot) taskDialog.form.target_root = d.libraryRoot
  }
  taskDialog.sourceForm.dir_path = preset.dir_path || '/'
  if (!taskDialog.form.name && preset.name) {
    taskDialog.form.name = preset.name
  }
  taskDialogSnapshot.value = serializeTaskDialog()
}

defineExpose({
  openCreateWithPreset,
  setStorageFilter(key: string) {
    taskStorageFilter.value = key || 'all'
  },
})
</script>

<template>
  <div class="space-y-4">
    <!-- 顶部轻量工具条（告别冗余灰框说明与重复的综艺策略条） -->
    <div class="flex flex-wrap items-center justify-between gap-2.5">
      <div class="flex w-full flex-wrap items-center gap-2 sm:w-auto">
        <div class="relative w-full sm:w-64">
          <Search
            class="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[hsl(var(--muted-foreground))]"
          />
          <Input v-model="taskKeyword" class="h-9 rounded-xl pl-9 text-xs" placeholder="搜目录别名 / 源路径 / 目标目录" />
        </div>
        <select
          v-if="storageFilterOptions.length > 6"
          v-model="taskStorageFilter"
          class="h-9 w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs sm:w-44"
          title="按存储与网盘账号筛选监控目录"
        >
          <option v-for="opt in storageFilterOptions" :key="opt.key" :value="opt.key">
            {{ opt.label }}
          </option>
        </select>
        <div
          v-else-if="storageFilterOptions.length > 2"
          class="flex flex-wrap items-center gap-1 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-1"
        >
          <button
            v-for="opt in storageFilterOptions"
            :key="opt.key"
            type="button"
            class="rounded-lg px-2.5 py-1 text-xs font-medium transition cursor-pointer"
            :class="
              taskStorageFilter === opt.key
                ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))] shadow-2xs'
                : 'text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))]'
            "
            @click="taskStorageFilter = opt.key"
          >
            {{ opt.label }}
          </button>
        </div>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <Button
          v-if="filteredTasks.length"
          variant="outline"
          size="sm"
          class="h-9 rounded-xl text-xs"
          @click="toggleAllCardsExpanded"
        >
          <ChevronUp v-if="allCardsExpanded" class="mr-1.5 h-3.5 w-3.5" />
          <ChevronDown v-else class="mr-1.5 h-3.5 w-3.5" />
          {{ allCardsExpanded ? '全部收起' : '全部展开' }}
        </Button>
        <Button variant="outline" size="sm" class="h-9 rounded-xl text-xs" :disabled="tasksLoading" @click="loadTasks(true)">
          <RefreshCw class="mr-1.5 h-3.5 w-3.5" :class="tasksLoading ? 'animate-spin' : ''" />
          刷新
        </Button>
        <Button size="sm" class="h-9 rounded-xl text-xs" :disabled="!canWrite" @click="openTaskDialog()">
          <Plus class="mr-1.5 h-3.5 w-3.5" />
          新建监控目录
        </Button>
      </div>
    </div>

    <div
      v-if="washPaused"
      role="status"
      class="flex items-center gap-2 rounded-xl border border-[#E5B869]/35 bg-[#E5B869]/10 px-3.5 py-2.5 text-xs leading-relaxed text-[hsl(var(--foreground))]"
    >
      <ProFeatureBadge hint="智能洗版与画质择优" />
      <span>当前使用标准整理规则。智能洗版设置已保留，仍可查看和编辑，不影响日常整理。</span>
    </div>

    <!-- 追剧洗版 ↔ 监控整理联动体检提示 -->
    <div
      v-if="mismatchedWashTasks.length"
      data-testid="wash-linkage-notice"
      class="flex flex-wrap items-center justify-between gap-2.5 rounded-2xl border border-amber-500/40 bg-amber-500/10 px-4 py-2.5 text-xs text-amber-900 dark:text-amber-200"
    >
      <div class="flex min-w-[min(14rem,100%)] flex-1 items-start gap-2">
        <TriangleAlert class="mt-0.5 h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
        <div class="space-y-0.5 leading-relaxed">
          <div class="font-semibold">
            已开启全站画质自动洗版，但 {{ mismatchedWashTasks.length }} 个监控整理目录尚未开启「智能洗版」
          </div>
          <p class="text-[11px] opacity-90">
            涉及目录：{{ mismatchedWashTasks.map((t) => t.name).join('、') }}（当前冲突策略为跳过/移入冗余区，后续新洗出的高画质版本可能无法自动替换旧版入库）。
          </p>
        </div>
      </div>
      <Button
        v-if="canWrite"
        size="sm"
        class="h-8 shrink-0 rounded-xl bg-amber-600 px-3 text-xs text-white hover:bg-amber-700"
        :disabled="aligningWashTasks"
        @click="handleAlignWashTasks"
      >
        <Loader2 v-if="aligningWashTasks" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
        <Sparkles v-else class="mr-1.5 h-3.5 w-3.5" />
        {{ aligningWashTasks ? '升级中...' : '一键升级为智能洗版' }}
      </Button>
    </div>
    <div
      v-if="upgradeQualityTokenTasks.length"
      data-testid="wash-quality-token-tip"
      class="rounded-xl border border-sky-500/30 bg-sky-500/[0.07] px-3.5 py-2 text-[11px] leading-relaxed text-sky-900 dark:text-sky-200"
    >
      提示：任务「{{ upgradeQualityTokenTasks.map((t) => t.name).join('、') }}」已开启智能洗版，且自定义文件名模板包含画质/编码变量（如 <code>{resolution}</code> / <code>{quality}</code>），不同清晰度文件名不会同名碰撞；如希望同名替换旧版，可保持默认精简命名模板。
    </div>

    <!-- v2.39.13: MP v2 图 2 同款「多列可折叠监控目录卡片网格」（3~4 列并排，零横向滚动条） -->
    <div v-if="tasksLoading && !tasks.length" class="grid gap-3.5 sm:grid-cols-2 lg:grid-cols-3">
      <Skeleton v-for="index in 3" :key="index" class="h-52 rounded-2xl" />
    </div>
    <div
      v-else-if="!filteredTasks.length"
      class="rounded-2xl border border-dashed border-[hsl(var(--border))] bg-[hsl(var(--card)/0.6)] px-4 py-14 text-center"
    >
      <ListChecks class="mx-auto h-8 w-8 text-[hsl(var(--muted-foreground)/0.6)]" />
      <p class="mt-3 text-sm font-medium text-[hsl(var(--foreground))]">
        {{ tasks.length ? '没有匹配的监控目录' : '还没有配置监控与整理目录' }}
      </p>
      <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">
        点击右上角「新建监控目录」，即可一站配置监控源目录、轮询周期与自动整理目标库
      </p>
    </div>
    <div v-else class="grid items-start gap-3.5 sm:grid-cols-2 xl:grid-cols-3">
      <article
        v-for="(row, idx) in filteredTasks"
        :key="row.id"
        class="flex flex-col justify-between rounded-2xl border bg-[hsl(var(--card))] p-4 shadow-2xs transition hover:border-[hsl(var(--primary)/0.4)] hover:shadow-sm"
        :class="row.enabled ? 'border-[hsl(var(--border))]' : 'border-[hsl(var(--border)/0.65)] opacity-75'"
      >
        <div>
          <!-- 卡片顶部：别名 + 启用开关 + 折叠按钮 -->
          <div class="flex items-start justify-between gap-2">
            <div class="min-w-0 flex-1">
              <div class="flex items-center gap-1.5">
                <FolderOpen class="h-4 w-4 shrink-0 text-[hsl(var(--primary))]" />
                <h3 class="truncate text-sm font-semibold text-[hsl(var(--foreground))]" :title="row.name">
                  {{ row.name }}
                </h3>
              </div>
              <div class="mt-1.5 flex flex-wrap items-center gap-1.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                <span class="rounded-md bg-[hsl(var(--muted))] px-1.5 py-0.5 font-medium text-[hsl(var(--foreground))]">
                  {{ sourceById(row.source_id)?.source_type === 'local' ? '本地目录' : (sourceById(row.source_id)?.account_name || sourceTypeLabel(sourceById(row.source_id))) }}
                </span>
                <span
                  v-if="sourceById(row.source_id)?.effective_strategy_label"
                  class="rounded-full bg-emerald-500/12 px-2 py-0.5 font-medium text-emerald-700 dark:text-emerald-300"
                  :title="sourceById(row.source_id)?.effective_strategy_hint || ''"
                >
                  {{ sourceById(row.source_id)?.effective_strategy_label }}
                </span>
                <span v-if="sourceById(row.source_id)?.poll_seconds">
                  每 {{ pollText(sourceById(row.source_id)?.poll_seconds || 0) }}
                </span>
              </div>
            </div>

            <div class="flex shrink-0 items-center gap-1.5">
              <ToggleSwitch
                :model-value="row.enabled"
                :disabled="!canWrite"
                @update:model-value="(value: boolean) => toggleTask(row, value)"
              />
              <button
                type="button"
                class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] p-1 text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                :title="isCardExpanded(row.id, idx) ? '收起详情' : '展开详情'"
                @click="toggleCardExpanded(row.id, idx)"
              >
                <ChevronUp v-if="isCardExpanded(row.id, idx)" class="h-3.5 w-3.5" />
                <ChevronDown v-else class="h-3.5 w-3.5" />
              </button>
            </div>
          </div>

          <!-- 源 → 目标路径卡片（展开/折叠常显，一眼清晰） -->
          <div class="mt-3 rounded-xl border border-[hsl(var(--border)/0.6)] bg-[hsl(var(--muted)/0.28)] px-3 py-2 font-mono text-[11px] space-y-1">
            <div class="flex items-center gap-1.5 min-w-0">
              <span class="shrink-0 rounded bg-[hsl(var(--muted))] px-1 font-sans text-[10px] text-[hsl(var(--muted-foreground))]">源</span>
              <span class="truncate text-[hsl(var(--muted-foreground))]" :title="sourceById(row.source_id)?.dir_path || ''">
                {{ sourceById(row.source_id)?.dir_path || sourceName(row.source_id) }}
              </span>
            </div>
            <div class="flex items-center gap-1.5 min-w-0">
              <span class="shrink-0 rounded bg-emerald-500/12 px-1 font-sans text-[10px] text-emerald-700 dark:text-emerald-400">目</span>
              <span class="truncate font-medium text-[hsl(var(--foreground))]" :title="row.target_root">
                {{ row.action_type === 'rename' ? '原地重命名（不移动目录）' : (row.target_root || '—') }}
              </span>
            </div>
          </div>

          <!-- 展开详情：MP v2 风格两列核心属性与后处理开关预览 -->
          <div v-if="isCardExpanded(row.id, idx)" class="mt-3 space-y-2.5 border-t border-[hsl(var(--border)/0.65)] pt-3 text-xs">
            <div class="grid grid-cols-2 gap-2">
              <div class="rounded-lg bg-[hsl(var(--muted)/0.35)] px-2.5 py-1.5">
                <div class="text-[10.5px] text-[hsl(var(--muted-foreground))]">媒体类型</div>
                <div class="mt-0.5 font-medium text-[hsl(var(--foreground))]">{{ mediaTypeText(row.media_type) }}</div>
              </div>
              <div class="rounded-lg bg-[hsl(var(--muted)/0.35)] px-2.5 py-1.5">
                <div class="text-[10.5px] text-[hsl(var(--muted-foreground))]">整理动作</div>
                <div class="mt-0.5 font-medium text-[hsl(var(--foreground))]">{{ actionTypeText(row.action_type) }}</div>
              </div>
            </div>
            <div class="flex flex-wrap items-center gap-1.5 text-[10.5px]">
              <span class="rounded-md border border-[hsl(var(--border))] px-1.5 py-0.5 text-[hsl(var(--muted-foreground))]">
                布局：{{ dirLayoutText(row.dir_layout || 'auto') }}
              </span>
              <span
                v-for="pa in normalizePostActions(row.post_actions)"
                :key="pa"
                class="rounded-md bg-emerald-500/10 px-1.5 py-0.5 font-medium text-emerald-700 dark:text-emerald-400"
              >
                {{ POST_ACTION_OPTIONS.find((o) => o.value === pa)?.label || pa }}
              </span>
            </div>
            <div class="flex items-center justify-between text-[11px] text-[hsl(var(--muted-foreground))]">
              <span>最近运行：{{ formatTime(row.last_run_at) }}</span>
              <span v-if="row.last_error" class="inline-flex items-center gap-1 text-rose-500 font-medium" :title="organizeErrorText(row.last_error)">
                <TriangleAlert class="h-3 w-3" />
                上次失败
              </span>
            </div>
          </div>
        </div>

        <!-- 底部快捷动作条（左侧清爽 3 按钮：编辑 / 试运行 / 执行；扫描移入右侧图标区） -->
        <div class="mt-3 flex flex-wrap items-center justify-between gap-1.5 border-t border-[hsl(var(--border)/0.65)] pt-2.5">
          <div class="flex flex-wrap items-center gap-1">
            <Button variant="outline" size="sm" class="h-7 rounded-lg px-2 text-[11px]" :disabled="!canWrite" @click="openTaskDialog(row)">
              <Pencil class="mr-1 h-3 w-3" />
              编辑
            </Button>
            <Button
              variant="outline"
              size="sm"
              class="h-7 rounded-lg px-2 text-[11px]"
              :disabled="!canRun"
              title="直接试运行生成预演计划表，不移动或重命名任何文件"
              @click="handlePlan(row)"
            >
              <Play class="mr-1 h-3 w-3" />
              试运行
            </Button>
            <Button
              variant="outline"
              size="sm"
              class="h-7 rounded-lg px-2 text-[11px] text-amber-700 dark:text-amber-300"
              :disabled="!canWrite"
              title="按整理规则立即真实落盘（点击弹出确认）"
              @click="openApplyConfirm(row)"
            >
              <Zap class="mr-1 h-3 w-3" />
              执行
            </Button>
          </div>
          <div class="flex items-center gap-0.5">
            <button
              type="button"
              class="rounded-lg p-1.5 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] cursor-pointer disabled:opacity-45"
              title="立即扫描该监控源目录"
              :disabled="!canRun"
              @click="handleScanTaskSource(row)"
            >
              <Radar class="h-3.5 w-3.5" />
            </button>
            <button
              type="button"
              class="rounded-lg p-1.5 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] cursor-pointer"
              title="查看运行记录"
              @click="openRunDrawer(row)"
            >
              <History class="h-3.5 w-3.5" />
            </button>
            <button
              type="button"
              class="rounded-lg p-1.5 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] cursor-pointer"
              title="克隆目录配置"
              :disabled="!canWrite"
              @click="handleCloneTask(row)"
            >
              <Copy class="h-3.5 w-3.5" />
            </button>
            <button
              type="button"
              class="rounded-lg p-1.5 text-rose-500 hover:bg-rose-500/10 cursor-pointer"
              title="删除目录（无引用监控源将自动清理）"
              :disabled="!canWrite"
              @click="handleDeleteTask(row)"
            >
              <Trash2 class="h-3.5 w-3.5" />
            </button>
          </div>
        </div>
      </article>
    </div>

    <!-- 新建 / 编辑监控与整理任务（一体化配置监控目录与整理规则） -->
    <MonitorModal
      :open="taskDialog.visible"
      :title="taskDialog.isEdit ? '编辑监控与整理任务' : '新建监控与整理任务'"
      :icon="Radar"
      width="max-w-4xl"
      @close="requestCloseTaskDialog"
    >
      <div class="space-y-4">
        <!-- 新建场景一键预设卡（3 张常见场景预设） -->
        <div v-if="!taskDialog.isEdit" class="space-y-2">
          <div class="flex items-center justify-between gap-2 text-xs">
            <span class="inline-flex items-center gap-1.5 font-semibold text-[hsl(var(--foreground))]">
              <Sparkles class="h-3.5 w-3.5 text-[hsl(var(--primary))]" />
              一键场景预设（点击自动填好推荐参数）
            </span>
            <span class="text-[11px] text-[hsl(var(--muted-foreground))]">套用后仍可自由微调每一项</span>
          </div>
          <div class="grid gap-2 sm:grid-cols-3">
            <button
              v-for="preset in TASK_SCENARIO_PRESETS"
              :key="preset.id"
              type="button"
              class="flex flex-col items-start rounded-xl border p-2.5 text-left transition cursor-pointer"
              :class="
                activeScenarioPreset === preset.id
                  ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.08)] shadow-2xs'
                  : 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.2)] hover:border-[hsl(var(--primary)/0.45)] hover:bg-[hsl(var(--muted)/0.38)]'
              "
              @click="applyScenarioPreset(preset.id)"
            >
              <div class="flex w-full items-center justify-between gap-1.5">
                <span class="text-xs font-semibold text-[hsl(var(--foreground))]">{{ preset.title }}</span>
                <span class="rounded-full bg-[hsl(var(--primary)/0.14)] px-1.5 py-0.5 text-[10px] font-medium text-[hsl(var(--primary))]">
                  {{ preset.badge }}
                </span>
              </div>
              <p class="mt-1 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">{{ preset.desc }}</p>
            </button>
          </div>
        </div>

        <!-- 保存错误 / 缺配置一键修复提示 -->
        <div
          v-if="taskDialogError"
          class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-rose-500/35 bg-rose-500/10 px-3.5 py-2.5 text-xs text-rose-700 dark:text-rose-300"
        >
          <span class="min-w-0 flex-1">{{ taskDialogError.message }}</span>
          <div class="flex shrink-0 items-center gap-1.5">
            <Button
              v-if="taskDialogError.fixPath"
              type="button"
              size="sm"
              variant="outline"
              class="h-7 rounded-lg border-rose-500/40 bg-[hsl(var(--background)/0.85)] px-2.5 text-[11px] text-rose-700 hover:bg-rose-500/15 dark:text-rose-200"
              @click="jumpToQuickFix(taskDialogError.fixPath)"
            >
              {{ taskDialogError.fixLabel }} →
            </Button>
            <button
              type="button"
              class="rounded-md p-1 opacity-70 hover:opacity-100 cursor-pointer"
              aria-label="关闭错误提示"
              @click="taskDialogError = null"
            >
              <X class="h-3.5 w-3.5" />
            </button>
          </div>
        </div>

        <div
          v-if="!isLocalSourceForm && canReadDriveAccounts && availableDriveAccounts.length === 0"
          class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-500/35 bg-amber-500/10 px-3.5 py-2 text-xs text-amber-800 dark:text-amber-200"
        >
          <span>没有可用于监控整理的网盘账号，请添加主号或独立账号，或切换为「本地目录」。</span>
          <Button
            type="button"
            size="sm"
            variant="outline"
            class="h-7 shrink-0 rounded-lg border-amber-500/40 bg-[hsl(var(--background)/0.85)] px-2.5 text-[11px]"
            @click="jumpToQuickFix('/drives')"
          >
            去绑定网盘 →
          </Button>
        </div>

        <div class="grid gap-4 sm:grid-cols-3">
          <label class="block sm:col-span-2">
            <span class="field-label">任务名称</span>
            <Input v-model="taskDialog.form.name" placeholder="例如：夸克 待整理 → 媒体库" />
          </label>
          <div>
            <span class="field-label">启用</span>
            <ToggleSwitch v-model="taskDialog.form.enabled" />
          </div>
        </div>

        <!-- 一体化监控来源配置区：直接填写账号 / 源目录 / 轮询与监控策略 -->
        <div class="modal-inset rounded-2xl p-3.5 space-y-3">
          <div class="flex items-center gap-2 text-xs font-semibold text-[hsl(var(--foreground))]">
            <Radar class="h-3.5 w-3.5 text-[hsl(var(--primary))]" />
            <span>监控来源目录</span>
          </div>

          <div
            v-if="boundSourceSharedCount > 1"
            class="rounded-lg border border-amber-500/35 bg-amber-500/10 px-3 py-1.5 text-[11px] text-amber-700 dark:text-amber-300"
          >
            提示：当前监控源同时被 {{ boundSourceSharedCount }} 个整理任务共用，修改来源目录或轮询间隔会同步生效于关联任务。
          </div>

          <div class="flex flex-wrap items-center gap-3">
              <div class="inline-flex flex-wrap gap-1 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] p-1">
                <button
                  v-for="option in SOURCE_TYPE_OPTIONS"
                  :key="option.value"
                  type="button"
                  class="rounded-lg px-2.5 py-1 text-xs font-medium transition-colors cursor-pointer"
                  :class="
                    taskDialog.sourceForm.source_type === option.value
                      ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))] shadow-xs'
                      : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
                  "
                  @click="selectInlineSourceType(option.value)"
                >
                  {{ option.label }}
                </button>
              </div>
              <span v-if="isOfflineSourceForm" class="text-[11px] text-[hsl(var(--primary))]">
                自动过滤下载临时文件并等待文件大小停稳后再整理
              </span>
            </div>

            <div class="grid gap-3 sm:grid-cols-12">
              <label v-if="!isLocalSourceForm" class="block sm:col-span-4">
                <span class="field-label">{{ isOfflineSourceForm ? '支持离线的网盘账号' : '网盘账号' }}</span>
                <select
                  v-if="canReadDriveAccounts"
                  v-model="taskDialog.sourceForm.account_name"
                  :disabled="!selectableDriveAccounts.length"
                  :class="selectClass"
                >
                  <option value="" disabled>{{ isOfflineSourceForm ? '选择支持离线的网盘账号' : '选择网盘账号' }}</option>
                  <option v-if="monitorAccountWarning" :value="taskDialog.sourceForm.account_name" disabled>
                    {{ taskDialog.sourceForm.account_name }}（不可用）
                  </option>
                  <option v-for="acc in selectableDriveAccounts" :key="acc.id" :value="acc.name">
                    {{ acc.name }}（{{ acc.drive_type }}）
                  </option>
                </select>
                <Input
                  v-else
                  v-model="taskDialog.sourceForm.account_name"
                  placeholder="请填写网盘账号名称"
                />
                <span v-if="monitorAccountWarning" class="block text-xs text-amber-600 dark:text-amber-400">{{ monitorAccountWarning }}</span>
                <span v-else-if="canReadDriveAccounts && isOfflineSourceForm && !selectableDriveAccounts.length" class="block text-xs text-amber-600 dark:text-amber-400">
                  暂无支持离线下载的可用账号，请改选其他监控方式。
                </span>
              </label>

              <label class="block" :class="isLocalSourceForm ? 'sm:col-span-12' : 'sm:col-span-8'">
                <span class="field-label">{{ isLocalSourceForm ? '本地绝对路径（容器内）' : isOfflineSourceForm ? '离线下载目录（网盘内）' : '监控源目录（网盘内）' }}</span>
                <div class="flex items-center gap-1.5">
                  <Input
                    v-model="taskDialog.sourceForm.dir_path"
                    :placeholder="isLocalSourceForm ? '/media/待整理' : isOfflineSourceForm ? '/离线下载' : '例如：/媒体库/待整理'"
                    class="flex-1"
                  />
                  <button
                    type="button"
                    class="inline-flex h-10 w-10 shrink-0 items-center justify-center rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] text-[hsl(var(--muted-foreground))] transition-colors hover:border-[hsl(var(--primary)/0.5)] hover:bg-[hsl(var(--muted)/0.5)] hover:text-[hsl(var(--primary))] cursor-pointer"
                    title="浏览并选择目录"
                    aria-label="选择监控源目录"
                    @click.prevent="openTaskDirPicker('source_dir')"
                  >
                    <FolderOpen class="h-4 w-4" />
                  </button>
                </div>
                <div v-if="isOfflineSourceForm" class="mt-1 flex flex-wrap gap-1.5 text-[11px]">
                  <button
                    v-for="preset in ['/离线下载', '/离线磁力', '/云下载', '/来自：分享']"
                    :key="preset"
                    type="button"
                    class="rounded-md border border-[hsl(var(--border))] px-2 py-0.5 text-[hsl(var(--muted-foreground))] hover:border-[hsl(var(--primary))] hover:text-[hsl(var(--primary))] cursor-pointer"
                    @click="taskDialog.sourceForm.dir_path = preset"
                  >
                    {{ preset }}
                  </button>
                </div>
              </label>
            </div>

            <div class="grid gap-3 sm:grid-cols-12">
              <div class="sm:col-span-2">
                <span class="field-label">递归子目录</span>
                <ToggleSwitch v-model="taskDialog.sourceForm.recursive" />
              </div>
              <label class="block sm:col-span-3">
                <span class="field-label">轮询间隔（秒，0=仅手动）</span>
                <input
                  v-model.number="taskDialog.sourceForm.poll_seconds"
                  type="number"
                  min="0"
                  max="86400"
                  step="60"
                  class="field-input"
                />
              </label>
              <label class="block sm:col-span-2">
                <span class="field-label">停稳扫描次数</span>
                <input
                  v-model.number="taskDialog.sourceForm.settle_scans"
                  type="number"
                  min="0"
                  max="20"
                  class="field-input"
                />
              </label>
              <label class="block sm:col-span-5">
                <span class="field-label">排除关键词（可选，逗号分隔）</span>
                <Input
                  v-model="taskDialog.sourceForm.exclude_keywords"
                  placeholder="留空用默认（自动排除预告/花絮）"
                />
              </label>
            </div>

            <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--background)/0.6)] p-2.5 space-y-1.5">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <span class="text-xs font-medium text-[hsl(var(--foreground))]">
                  分网盘监控策略
                </span>
                <select
                  v-model="taskDialog.sourceForm.monitor_mode"
                  class="h-7 rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
                >
                  <option v-for="opt in monitorModeSelectOptions" :key="opt.value" :value="opt.value">
                    {{ opt.label }}
                  </option>
                </select>
              </div>
              <label
                v-if="isInline115Account && taskDialog.sourceForm.monitor_mode !== 'full_poll'"
                class="flex items-center gap-2 rounded-lg border border-[hsl(var(--border)/0.6)] bg-[hsl(var(--card)/0.7)] px-2.5 py-1.5 text-[11px] text-[hsl(var(--foreground))] cursor-pointer"
              >
                <input
                  v-model="has115OfflineDownloads"
                  type="checkbox"
                  class="h-3.5 w-3.5 accent-[hsl(var(--primary))]"
                  :disabled="taskDialog.sourceForm.source_type === 'offline' || isCloud115OfflineDir(taskDialog.sourceForm.dir_path)"
                />
                <span>此目录含 115 离线下载（改走站内直推 + 定时兜底，避免 115 生活事件漏检）</span>
              </label>
              <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                <span class="font-medium text-emerald-700 dark:text-emerald-300">
                  {{
                    taskDialog.sourceForm.monitor_mode === 'auto'
                      ? inferInlineAutoStrategyText(taskDialog.sourceForm.source_type, taskDialog.sourceForm.account_name).label
                      : getMonitorModeMeta(taskDialog.sourceForm.monitor_mode).label
                  }}：
                </span>
                {{
                  taskDialog.sourceForm.monitor_mode === 'auto'
                    ? inferInlineAutoStrategyText(taskDialog.sourceForm.source_type, taskDialog.sourceForm.account_name).hint
                    : getMonitorModeMeta(taskDialog.sourceForm.monitor_mode).plainHint
                }}
              </p>
              <p class="text-[10.5px] leading-relaxed text-[hsl(var(--muted-foreground))] border-t border-[hsl(var(--border)/0.55)] pt-1.5">
                <span class="font-medium text-[hsl(var(--foreground))]">两项关系：</span>
                <template v-if="isLocalSourceForm">
                  本地目录靠系统实时监听（inotify）落盘即触发，上方「轮询间隔」仅作 SMB/NFS 网络挂载盘的低频兜底。
                </template>
                <template v-else>
                  上方「轮询间隔」管<b>多久定时检查一次</b>（0 仅手动），此处「分网盘策略」管<b>每次检查怎么省 API 找新文件</b>；本系统内转存/离线完成后 8 秒内会自动直推唤醒，不受轮询限制。
                  <template v-if="isInline115NormalDrive">
                    若 115 账号页已开「生活事件监听」，网盘外部变动也会自动唤醒，此处轮询仅作 6 小时防漏兜底。
                  </template>
                </template>
              </p>
              <p
                v-if="taskDialog.sourceForm.monitor_mode !== 'auto'"
                class="text-[10px] leading-relaxed text-[hsl(var(--muted-foreground))]"
              >
                适用范围：<span class="font-medium text-[hsl(var(--foreground))]">{{ getMonitorModeMeta(taskDialog.sourceForm.monitor_mode).suitable }}</span>
              </p>
              <p
                v-if="inferInlineDriveMismatchWarning(taskDialog.sourceForm.source_type, taskDialog.sourceForm.account_name, taskDialog.sourceForm.monitor_mode)"
                class="text-[10px] leading-relaxed text-amber-600 dark:text-amber-400"
              >
                提示：{{ inferInlineDriveMismatchWarning(taskDialog.sourceForm.source_type, taskDialog.sourceForm.account_name, taskDialog.sourceForm.monitor_mode) }}
              </p>
            </div>
        </div>

        <div>
          <span class="field-label">动作</span>
          <div class="inline-flex flex-wrap gap-1 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/40 p-1">
            <button
              v-for="option in ACTION_TYPE_OPTIONS"
              :key="option.value"
              type="button"
              class="rounded-lg px-3 py-1.5 text-xs font-medium transition-colors"
              :class="
                taskDialog.form.action_type === option.value
                  ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-sm'
                  : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
              "
              @click="taskDialog.form.action_type = option.value"
            >
              {{ option.label }}
            </button>
          </div>
          <p v-if="isRename" class="mt-1.5 text-xs text-[hsl(35_92%_45%)]">
            原地重命名只改文件名、不改目录：目标根目录、目录布局、目录模板、清理空目录已置灰，本次保存不生效。
          </p>
        </div>

        <label class="block">
          <span class="field-label">目标根目录（留空 = 用监控源目录）</span>
          <div class="flex items-center gap-1.5">
            <Input
              v-model="taskDialog.form.target_root"
              :disabled="isRename"
              placeholder="例如：/媒体库"
              class="flex-1"
            />
            <button
              type="button"
              :disabled="isRename"
              class="inline-flex h-10 w-10 shrink-0 items-center justify-center rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] text-[hsl(var(--muted-foreground))] transition-colors hover:border-[hsl(var(--primary)/0.5)] hover:bg-[hsl(var(--muted)/0.5)] hover:text-[hsl(var(--primary))] disabled:cursor-not-allowed disabled:opacity-40 cursor-pointer"
              title="浏览并选择目标根目录"
              aria-label="选择目标根目录"
              @click.prevent="openTaskDirPicker('target_root')"
            >
              <FolderOpen class="h-4 w-4" />
            </button>
          </div>
        </label>

        <div class="grid gap-4 sm:grid-cols-2">
          <label class="block">
            <span class="field-label">媒体类型</span>
            <select v-model="taskDialog.form.media_type" :class="selectClass">
              <option value="auto">自动判断</option>
              <option value="movie">电影</option>
              <option value="tv">剧集</option>
            </select>
          </label>
          <label class="block">
            <span class="field-label">冲突与洗版策略</span>
            <select v-model="taskDialog.form.conflict_policy" :class="selectClass">
              <option value="skip">跳过（保留旧版）</option>
              <option value="redundant">移入冗余区（推荐）</option>
              <option value="upgrade">智能洗版（同批择优 + 高优替换，旧版移入冗余区）</option>
              <option value="replace">覆盖（直接替换旧版）</option>
              <option value="coexist">共存（保留多版本）</option>
            </select>
          </label>
        </div>

        <div v-if="taskDialog.visible && taskDialog.form.use_tmdb && taskDialog.form.media_type !== 'movie'"
          class="grid min-w-0 gap-3 sm:grid-cols-[1fr_2fr]">
          <label v-if="taskDialog.form.media_type === 'tv'" class="block">
            <span class="field-label">查找专属剧集组</span>
            <Input v-model="groupLookupId" type="number" min="1" placeholder="输入剧集 TMDB ID" />
          </label>
          <TmdbEpisodeGroupSelect
            v-model="selectedOrder" :tmdb-id="lookupId"
          />
          <div v-if="taskDialog.form.media_type === 'tv' && (lookupId || Object.keys(taskDialog.form.workOrders).length)"
            class="flex flex-wrap items-center gap-2 text-xs sm:col-span-2">
            <label v-if="lookupId" class="inline-flex items-center gap-1.5">
              <input type="checkbox" :checked="perWork" @change="toggleWorkOrder" />单独设置此剧，优先于任务顺序
            </label>
            <button v-for="(entry, id) in taskDialog.form.workOrders" :key="id" type="button"
              class="rounded-lg border px-2 py-1 hover:border-[#E5B869]" @click="groupLookupId = String(id)">
              #{{ id }} · {{ entry.group_name || orderLabels[entry.mode] }}
            </button>
          </div>
          <p v-if="taskDialog.form.episodeOrder.episode_order_mode === 'episode_group'" class="text-xs text-amber-700 dark:text-[#E5B869] sm:col-span-2">
            此剧集组将用于整个任务，请确认监控目录只包含这部剧。
          </p>
        </div>

        <div
          v-if="showRedundantPanel"
          class="rounded-xl border border-[hsl(var(--primary)/0.35)] bg-[hsl(var(--primary)/0.06)] p-3.5 space-y-3"
        >
          <div class="text-xs font-semibold text-[hsl(var(--foreground))]">
            {{
              taskDialog.form.conflict_policy === 'upgrade'
                ? '智能洗版冗余区设置（被替换的旧低画质版与洗版淘汰副本将安全移入此目录，绝不硬删，支持一键还原）'
                : '冗余区设置（与目标库平级，不参与 STRM 生成；同名不同大小将标为待确认避免误移）'
            }}
          </div>
          <div
            v-if="selectedAccountRedundantOverride"
            class="rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-[11px] leading-relaxed text-amber-700 dark:text-amber-300"
          >
            <span class="font-semibold">已由全局自定义冗余目录强接管：</span>
            云盘账号「{{ selectedAccountRedundantOverride.accountName }}」当前已统一指定冗余根目录为
            <code class="rounded bg-amber-500/15 px-1 py-0.5 font-mono">{{ selectedAccountRedundantOverride.customRoot }}</code>
            ，本任务运行时将强制使用该路径（下方单任务根路径仅在关闭全局自定义开关后回退生效；如需修改请前往「整理 → 文件管理 → 整理冗余区」）。
          </div>
          <div class="grid gap-3 sm:grid-cols-3">
            <label class="block">
              <span class="field-label">冗余区根路径（默认 /冗余）</span>
              <Input v-model="taskDialog.form.redundant_root" placeholder="/冗余" />
            </label>
            <label class="block">
              <span class="field-label">子目录组织方式</span>
              <select v-model="taskDialog.form.redundant_layout" :class="selectClass">
                <option value="month">按年月（/冗余/YYYY-MM/...）</option>
                <option value="task">按任务名</option>
                <option value="flat">平铺原目录结构</option>
              </select>
            </label>
            <label class="block">
              <span class="field-label">建议保留天数（0=不限期）</span>
              <Input v-model.number="taskDialog.form.redundant_keep_days" type="number" min="0" max="3650" />
            </label>
          </div>
        </div>

        <!-- v2.51.0: 可视化自定义洗版规则（同批洗版择优 + 跨时间智能洗版共用） -->
        <div
          v-if="showWashRulesPanel"
          class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.22)] p-3.5 space-y-3.5"
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div>
              <div class="flex items-center gap-1.5 text-xs font-semibold text-[hsl(var(--foreground))]">
                <Sparkles class="h-3.5 w-3.5 text-[hsl(var(--primary))]" />
                <span>可视化自定义洗版规则</span>
                <ProFeatureBadge hint="智能洗版与画质择优" />
              </div>
              <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                按「排除黑名单 → 体积合规 → 清晰度顺序 → 片源顺序 → 加分标签/关键词 → 体积偏好」依次判优（同批去重与跨时间智能洗版共用）。
              </p>
            </div>
            <div class="flex flex-wrap items-center gap-1.5">
              <button
                type="button"
                class="rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 py-1 text-[11px] font-medium text-[hsl(var(--foreground))] transition hover:border-[hsl(var(--primary)/0.6)] hover:text-[hsl(var(--primary))] cursor-pointer"
                @click="applyWashPreset('4k_quality')"
              >
                4K 极致影音
              </button>
              <button
                type="button"
                class="rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 py-1 text-[11px] font-medium text-[hsl(var(--foreground))] transition hover:border-[hsl(var(--primary)/0.6)] hover:text-[hsl(var(--primary))] cursor-pointer"
                @click="applyWashPreset('balanced')"
              >
                均衡推荐
              </button>
              <button
                type="button"
                class="rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 py-1 text-[11px] font-medium text-[hsl(var(--foreground))] transition hover:border-[hsl(var(--primary)/0.6)] hover:text-[hsl(var(--primary))] cursor-pointer"
                @click="applyWashPreset('compact_1080p')"
              >
                省空间 1080p
              </button>
            </div>
          </div>

          <!-- 清晰度优先级（左高右低，点击箭头调序） -->
          <div class="space-y-1.5">
            <span class="block text-[11px] font-medium text-[hsl(var(--foreground))]">清晰度优先级（从左到右由高到低）</span>
            <div class="flex flex-wrap items-center gap-1.5">
              <div
                v-for="(code, idx) in taskDialog.form.wash_resolution_order"
                :key="code"
                class="inline-flex items-center gap-1 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2 py-1 text-xs"
              >
                <span class="inline-flex h-4 w-4 items-center justify-center rounded-full bg-[hsl(var(--primary)/0.14)] text-[10px] font-bold text-[hsl(var(--primary))]">
                  {{ idx + 1 }}
                </span>
                <span class="font-medium text-[hsl(var(--foreground))]">{{ WASH_RESOLUTION_LABELS[code] || code }}</span>
                <button
                  type="button"
                  class="rounded px-0.5 text-[11px] text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))] disabled:opacity-30 cursor-pointer"
                  :disabled="idx === 0"
                  title="提高优先级"
                  @click="moveWashOrderItem('wash_resolution_order', idx, -1)"
                >
                  ←
                </button>
                <button
                  type="button"
                  class="rounded px-0.5 text-[11px] text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))] disabled:opacity-30 cursor-pointer"
                  :disabled="idx === taskDialog.form.wash_resolution_order.length - 1"
                  title="降低优先级"
                  @click="moveWashOrderItem('wash_resolution_order', idx, 1)"
                >
                  →
                </button>
              </div>
            </div>
          </div>

          <!-- 片源优先级（左高右低，点击箭头调序） -->
          <div class="space-y-1.5">
            <span class="block text-[11px] font-medium text-[hsl(var(--foreground))]">片源质量优先级（从左到右由高到低）</span>
            <div class="flex flex-wrap items-center gap-1.5">
              <div
                v-for="(code, idx) in taskDialog.form.wash_source_order"
                :key="code"
                class="inline-flex items-center gap-1 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2 py-1 text-xs"
              >
                <span class="inline-flex h-4 w-4 items-center justify-center rounded-full bg-[hsl(var(--muted))] text-[10px] font-bold text-[hsl(var(--muted-foreground))]">
                  {{ idx + 1 }}
                </span>
                <span class="font-medium text-[hsl(var(--foreground))]">{{ WASH_SOURCE_LABELS[code] || code }}</span>
                <button
                  type="button"
                  class="rounded px-0.5 text-[11px] text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))] disabled:opacity-30 cursor-pointer"
                  :disabled="idx === 0"
                  title="提高优先级"
                  @click="moveWashOrderItem('wash_source_order', idx, -1)"
                >
                  ←
                </button>
                <button
                  type="button"
                  class="rounded px-0.5 text-[11px] text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))] disabled:opacity-30 cursor-pointer"
                  :disabled="idx === taskDialog.form.wash_source_order.length - 1"
                  title="降低优先级"
                  @click="moveWashOrderItem('wash_source_order', idx, 1)"
                >
                  →
                </button>
              </div>
            </div>
          </div>

          <!-- 加分特性快选胶囊 -->
          <div class="space-y-1.5">
            <span class="block text-[11px] font-medium text-[hsl(var(--foreground))]">优先加分特性（点击多选）</span>
            <div class="flex flex-wrap gap-1.5">
              <button
                v-for="tag in WASH_PREFER_TAG_OPTIONS"
                :key="tag.key"
                type="button"
                class="rounded-full border px-2.5 py-1 text-[11px] font-medium transition cursor-pointer"
                :class="
                  taskDialog.form.wash_prefer_tags.includes(tag.key)
                    ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.14)] text-[hsl(var(--primary))]'
                    : 'border-[hsl(var(--border))] bg-[hsl(var(--background))] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
                "
                @click="toggleWashPreferTag(tag.key)"
              >
                {{ taskDialog.form.wash_prefer_tags.includes(tag.key) ? '✓ ' : '' }}{{ tag.label }}
              </button>
            </div>
          </div>

          <!-- 体积偏好与合规区间 -->
          <div class="grid gap-3 sm:grid-cols-3">
            <label class="block">
              <span class="field-label">同画质体积偏好</span>
              <select v-model="taskDialog.form.wash_size_preference" :class="selectClass">
                <option value="larger">大体积优先（高码率）</option>
                <option value="smaller">小体积优先（省空间）</option>
              </select>
            </label>
            <label class="block">
              <span class="field-label">单文件最小体积（MB，0=不限）</span>
              <Input v-model.number="taskDialog.form.wash_min_size_mb" type="number" min="0" step="100" placeholder="0" />
            </label>
            <label class="block">
              <span class="field-label">单文件最大体积（MB，0=不限）</span>
              <Input v-model.number="taskDialog.form.wash_max_size_mb" type="number" min="0" step="512" placeholder="0" />
            </label>
          </div>

          <!-- 自定义加分关键词 & 黑名单 -->
          <div class="grid gap-3 sm:grid-cols-2">
            <label class="block">
              <span class="field-label">自定义加分关键词（压制组/偏好词，逗号分隔）</span>
              <Input
                v-model="taskDialog.form.wash_prefer_keywords_text"
                placeholder="例如：FRDS,CHD,WiKi,高码版"
              />
            </label>
            <label class="block">
              <span class="field-label">洗版黑名单关键词（低质/枪版降权或淘汰）</span>
              <Input
                v-model="taskDialog.form.wash_exclude_keywords_text"
                placeholder="tc,ts,cam,hdcam,抢先版,枪版"
              />
            </label>
          </div>
          <label class="inline-flex items-center gap-2 text-xs cursor-pointer text-[hsl(var(--foreground))]">
            <input v-model="taskDialog.form.wash_reject_excluded" type="checkbox" class="rounded" />
            命中黑名单关键词（如枪版 TC/TS/CAM）直接淘汰不入库（若配了冗余区则自动移入冗余区）
          </label>
        </div>

        <div class="grid gap-4 sm:grid-cols-3">
          <label class="block">
            <span class="field-label">目录布局</span>
            <select v-model="taskDialog.form.dir_layout" :class="selectClass" :disabled="isRename">
              <option value="auto">自动（分类/作品/季）</option>
              <option value="flat">平铺（作品直接放目标库）</option>
              <option value="source">沿用源目录结构</option>
              <option value="keep_category">保留源分类一层</option>
            </select>
          </label>
          <label class="block">
            <span class="field-label">单次最多作品数（0 = 不限）</span>
            <input
              v-model.number="taskDialog.form.max_works_per_run"
              type="number"
              min="0"
              max="10000"
              class="field-input"
            />
          </label>
          <div>
            <span class="field-label">不新建目录（目标不存在就跳过）</span>
            <ToggleSwitch v-model="taskDialog.form.no_new_dirs" :disabled="isRename" />
          </div>
        </div>

        <div class="grid gap-4 sm:grid-cols-4">
          <div>
            <span class="field-label">使用 TMDB 识别</span>
            <ToggleSwitch v-model="taskDialog.form.use_tmdb" />
          </div>
          <div>
            <span class="field-label">AI 兜底识别</span>
            <div class="flex items-center gap-2">
              <ToggleSwitch v-model="taskDialog.form.ai_enabled" />
              <router-link
                to="/settings?section=engines&sub=ai"
                class="whitespace-nowrap text-[11px] font-medium text-[hsl(var(--primary))] hover:underline"
              >
                配置 AI
              </router-link>
            </div>
          </div>
          <div>
            <span class="field-label">文件名输出「第N期」</span>
            <ToggleSwitch v-model="taskDialog.form.period_tag" />
          </div>
          <div>
            <span class="field-label">清理被搬空的源目录</span>
            <ToggleSwitch v-model="taskDialog.form.clean_empty_dirs" :disabled="isRename" />
          </div>
        </div>

        <div class="grid gap-4 sm:grid-cols-3">
          <div>
            <span class="field-label">联动搬移/改名伴随字幕</span>
            <ToggleSwitch v-model="taskDialog.form.move_sidecars" />
          </div>
          <label class="block sm:col-span-2">
            <span class="field-label">伴随字幕扩展名（留空 = 默认 .srt,.ass,.ssa,.sub,.vtt,.sup,.idx）</span>
            <Input
              v-model="taskDialog.form.sidecar_exts"
              :disabled="!taskDialog.form.move_sidecars"
              placeholder=".srt,.ass,.ssa,.sub,.vtt,.sup,.idx"
            />
          </label>
        </div>

        <div>
          <span class="field-label">执行后动作</span>
          <div class="flex flex-wrap gap-x-6 gap-y-2">
            <label
              v-for="option in POST_ACTION_OPTIONS"
              :key="option.value"
              class="flex items-center gap-2 text-sm text-[hsl(var(--foreground))]"
            >
              <input
                v-model="taskDialog.form.post_actions"
                type="checkbox"
                :value="option.value"
                class="h-4 w-4 rounded border-[hsl(var(--input))] accent-[hsl(var(--primary))]"
              />
              {{ option.label }}
            </label>
          </div>
        </div>

        <!-- 命名与识别：默认跟随全站「识别与命名中心」，任务级覆写收纳到折叠区 -->
        <div class="border-t border-[hsl(var(--border))] pt-3 space-y-3">
          <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] px-3.5 py-2.5 text-xs">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="flex flex-wrap items-center gap-2">
                <span class="font-semibold text-[hsl(var(--foreground))]">命名与识别：</span>
                <span v-if="!hasOrganizeNamingOverride" class="text-[hsl(var(--muted-foreground))]">
                  跟随全站默认（识别与命名中心）
                </span>
                <span v-else class="font-medium text-amber-600 dark:text-amber-400">
                  已为本任务配置单独覆写
                </span>
                <router-link
                  to="/settings?section=magic_regex"
                  class="text-[11px] font-medium text-[hsl(var(--primary))] hover:underline"
                >
                  去设置全局默认
                </router-link>
              </div>
              <button
                type="button"
                class="inline-flex items-center gap-1 rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 py-1 text-[11px] font-medium text-[hsl(var(--foreground))] hover:bg-[hsl(var(--muted)/0.5)] cursor-pointer"
                @click="showOrganizeNamingOverride = !showOrganizeNamingOverride"
              >
                <span>{{ showOrganizeNamingOverride ? '收起单独设置' : '仅对本任务单独设置（可选）' }}</span>
              </button>
            </div>
          </div>

          <div v-if="showOrganizeNamingOverride" class="space-y-4 rounded-xl border border-[hsl(var(--border))] p-3.5">
            <div class="space-y-2.5">
              <label class="block">
                <span class="field-label">综艺集号策略（普通电视剧零影响）</span>
                <select v-model="taskDialog.form.variety_episode_mode" :class="selectClass">
                  <option v-for="opt in VARIETY_EPISODE_MODE_OPTIONS" :key="opt.value" :value="opt.value">
                    {{ opt.label }}
                  </option>
                </select>
              </label>
              <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] px-3.5 py-2.5 text-xs space-y-1.5">
                <div class="flex flex-wrap items-center gap-2">
                  <span class="font-medium text-[hsl(var(--foreground))]">
                    {{ selectedTaskVarietyModeDetail.isInherit ? `当前继承全局：${selectedTaskVarietyModeDetail.title}` : selectedTaskVarietyModeDetail.title }}
                  </span>
                  <span class="rounded-full bg-[hsl(var(--primary)/0.14)] px-2 py-0.5 text-[10px] font-medium text-[hsl(var(--primary))]">
                    {{ selectedTaskVarietyModeDetail.isInherit ? `跟随全站（${selectedTaskVarietyModeDetail.effectiveLabel}）` : selectedTaskVarietyModeDetail.badge }}
                  </span>
                </div>
                <p class="leading-relaxed text-[hsl(var(--muted-foreground))]">
                  {{ selectedTaskVarietyModeDetail.summary }}
                </p>
                <p class="rounded bg-[hsl(var(--background)/0.85)] px-2.5 py-1.5 font-mono text-[11px] text-[hsl(var(--primary))]">
                  命名示例：{{ selectedTaskVarietyModeDetail.example }}
                </p>
              </div>
              <div class="grid gap-4 sm:grid-cols-2">
                <label class="block">
                  <span class="field-label">综艺加更/衍生版处理策略</span>
                  <select v-model="taskDialog.form.variety_extra_policy" :class="selectClass">
                    <option v-for="opt in VARIETY_EXTRA_POLICY_OPTIONS" :key="opt.value" :value="opt.value">
                      {{ opt.label }}
                    </option>
                  </select>
                </label>
                <label class="block">
                  <span class="field-label">附加衍生版关键词（可选，逗号分隔）</span>
                  <Input
                    v-model="taskDialog.form.variety_extra_keywords_text"
                    placeholder="默认内置：加更版,先导片,花絮,纯享版,剧透版等"
                  />
                </label>
              </div>
              <div class="space-y-2.5 border-t border-[hsl(var(--border)/0.6)] pt-2.5">
                <label class="block">
                  <span class="field-label">排除关键词（跳过不整理，逗号/换行分隔）</span>
                  <Input
                    v-model="taskDialog.form.exclude_keywords_text"
                    placeholder="示例：彩蛋, 预告, 花絮（独立于加更策略，人工锁定文件仍优先保留）"
                  />
                </label>
                <div
                  v-if="(taskDialog.form.variety_episode_mode || globalEpisodeMode) === 'tmdb_season'"
                  class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] px-3 py-2.5"
                >
                  <div class="flex flex-wrap items-center justify-between gap-2">
                    <div class="min-w-0 flex-1">
                      <div class="flex flex-wrap items-center gap-1.5 text-xs font-medium text-[hsl(var(--foreground))]">
                        <span>TMDB 未匹配到剧集时跳过不整理</span>
                        <span
                          v-if="!taskDialog.form.variety_episode_mode && globalEpisodeMode === 'tmdb_season'"
                          class="rounded-full bg-[hsl(var(--primary)/0.14)] px-1.5 py-0.5 text-[10px] font-normal text-[hsl(var(--primary))]"
                        >
                          沿用全站「精准对齐」策略
                        </span>
                      </div>
                      <p class="mt-0.5 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                        仅跳过 TMDB 0 候选文件，同日多集待确认正片、人工锁定覆盖与 TMDB 网络异常均保留保护。
                      </p>
                    </div>
                    <ToggleSwitch v-model="taskDialog.form.tmdb_season_skip_unmatched" />
                  </div>
                </div>
              </div>
            </div>

            <div class="border-t border-[hsl(var(--border))] pt-3">
              <div class="mb-3 flex flex-wrap items-center justify-between gap-2">
                <p class="text-xs font-semibold text-[hsl(var(--muted-foreground))]">
                  本任务命名格式（留空 = 沿用全站默认）
                </p>
                <div class="flex flex-wrap items-center gap-1.5">
                  <Button type="button" variant="outline" size="sm" class="h-7 text-[11px]" @click="resetNamingTemplatesToRecommended">
                    <RotateCcw class="mr-1 h-3 w-3" />
                    恢复推荐默认
                  </Button>
                  <Button type="button" variant="outline" size="sm" class="h-7 text-[11px]" @click="applyMpAutoFormatTemplates">
                    ✨ 套用多版本兼容格式
                  </Button>
                  <select
                    v-if="customNamingTemplates.length"
                    class="h-7 max-w-[190px] rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-[11px] text-[hsl(var(--foreground))]"
                    @change="applyCustomNamingTemplate($event)"
                  >
                    <option value="">套用自定义模板...</option>
                    <option v-for="tpl in customNamingTemplates" :key="tpl.id" :value="tpl.id">
                      ✨ {{ tpl.name }}
                    </option>
                  </select>
                </div>
              </div>
              <p
                v-if="isRename"
                class="mb-2.5 rounded-lg border border-amber-500/30 bg-amber-500/10 px-2.5 py-1.5 text-[11px] leading-relaxed text-amber-800 dark:text-amber-200"
              >
                当前整理方式为「原地重命名」，仅修改文件名不改动文件夹，因此目录模板已锁定；如需自定义目录名（如附加 <code class="font-mono">[tmdbid={tmdb_id}]</code>），请将上方「整理方式」切换为「移动到目标库」。
              </p>
              <div class="grid gap-4 sm:grid-cols-3">
                <label class="block">
                  <span class="field-label">电影目录模板</span>
                  <Input v-model="taskDialog.form.movie_dir_template" :disabled="isRename" :placeholder="dirPlaceholder" />
                </label>
                <label class="block">
                  <span class="field-label">剧集目录模板</span>
                  <Input v-model="taskDialog.form.tv_dir_template" :disabled="isRename" :placeholder="dirPlaceholder" />
                </label>
                <label class="block">
                  <span class="field-label">季目录模板</span>
                  <Input
                    v-model="taskDialog.form.season_folder_template"
                    :disabled="isRename"
                    placeholder="Season {season:02d}"
                  />
                </label>
              </div>
              <p v-if="appendFolderTmdbId" class="mt-1.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                全站已开启文件夹自动附带影片编号
              </p>
              <div class="mt-4 grid gap-4 sm:grid-cols-2">
                <div class="space-y-1.5">
                  <span class="field-label !mb-0 block">电影文件名模板</span>
                  <Input
                    v-model="taskDialog.form.movie_rename_template"
                    placeholder="留空 = 继承全局"
                  />
                  <p
                    v-if="taskDialog.form.movie_rename_template.trim().startsWith('$')"
                    class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]"
                  >
                    当前沿用历史 <code class="rounded bg-[hsl(var(--muted))] px-1 font-mono">{{ taskDialog.form.movie_rename_template.trim() }}</code> 旧格式（仍可正常使用）；如需切换至全站统一格式，可点击上方「恢复推荐默认」。
                  </p>
                </div>
                <div class="space-y-1.5">
                  <span class="field-label !mb-0 block">剧集文件名模板</span>
                  <Input
                    v-model="taskDialog.form.tv_rename_template"
                    placeholder="留空 = 继承全局"
                  />
                  <p
                    v-if="taskDialog.form.tv_rename_template.trim().startsWith('$')"
                    class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]"
                  >
                    当前沿用历史 <code class="rounded bg-[hsl(var(--muted))] px-1 font-mono">{{ taskDialog.form.tv_rename_template.trim() }}</code> 旧格式（仍可正常使用）；如需切换至全站统一格式，可点击上方「恢复推荐默认」。
                  </p>
                </div>
              </div>
              <!-- 纯前端实时样例目录树预览条 -->
              <div class="mt-3 rounded-xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--muted)/0.3)] px-3 py-2.5 text-[11px] space-y-1.5">
                <div class="flex items-center justify-between gap-2">
                  <span class="font-semibold text-[hsl(var(--foreground))]">实时样例目录树预览</span>
                  <span class="text-[10.5px] text-[hsl(var(--muted-foreground))]">纯前端即时渲染，所见即所得</span>
                </div>
                <div class="space-y-1 font-mono text-[11px] leading-relaxed">
                  <div class="flex items-start gap-1.5 min-w-0">
                    <span class="shrink-0 rounded bg-sky-500/12 px-1.5 py-0.5 font-sans text-[10px] font-medium text-sky-700 dark:text-sky-300">电影</span>
                    <span class="break-all text-[hsl(var(--foreground))]">{{ sampleTreePreview.movie }}</span>
                  </div>
                  <div class="flex items-start gap-1.5 min-w-0">
                    <span class="shrink-0 rounded bg-emerald-500/12 px-1.5 py-0.5 font-sans text-[10px] font-medium text-emerald-700 dark:text-emerald-300">剧集</span>
                    <span class="break-all text-[hsl(var(--foreground))]">{{ sampleTreePreview.tv }}</span>
                  </div>
                </div>
              </div>
            </div>

            <div class="space-y-2 border-t border-[hsl(var(--border))] pt-3">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <span class="field-label !mb-0">本任务专属片名纠正（留空 = 沿用全站设置）</span>
                <div class="flex flex-wrap items-center gap-3">
                  <button
                    type="button"
                    class="text-[11px] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] hover:underline cursor-pointer"
                    @click="toggleTaskWordsRawMode"
                  >
                    {{ taskWordsRawMode ? '切回逐行编辑' : '高级：直接编辑规则原文' }}
                  </button>
                  <router-link
                    to="/settings?section=magic_regex&sub=identify_words"
                    class="text-[11px] font-medium text-[hsl(var(--primary))] hover:underline"
                  >
                    管理全站片名纠正 →
                  </router-link>
                </div>
              </div>
              <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                识别片名前，先按这里的规则替换或删掉多余文字（例如去掉文件名里的压制组水印、清晰度后缀，或把易混淆别名改成标准片名）。
              </p>

              <div v-if="!taskWordsRawMode" class="space-y-2">
                <div
                  v-for="(wordRow, idx) in taskWordRows"
                  :key="idx"
                  class="grid gap-2 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.22)] p-2 sm:grid-cols-[120px_1fr_1fr_auto] sm:items-center"
                >
                  <select
                    :value="wordRow.rule_type"
                    class="h-8 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))] focus:outline-none focus:ring-2 focus:ring-[hsl(var(--ring))]"
                    @change="updateTaskWordRowType(idx, ($event.target as HTMLSelectElement).value as TaskIdentifyRuleType)"
                  >
                    <option value="replace">替换文字</option>
                    <option value="ignore">删掉词语</option>
                    <option value="regex_replace">按格式替换</option>
                  </select>
                  <Input
                    v-model="wordRow.pattern"
                    class="h-8 text-xs"
                    :placeholder="taskWordPatternPlaceholder(wordRow.rule_type)"
                    @update:model-value="syncTaskWordsFromRows"
                  />
                  <Input
                    v-if="wordRow.rule_type !== 'ignore'"
                    v-model="wordRow.replacement"
                    class="h-8 text-xs"
                    placeholder="改成（留空表示直接删掉）"
                    @update:model-value="syncTaskWordsFromRows"
                  />
                  <span
                    v-else
                    class="px-2 text-[11px] text-[hsl(var(--muted-foreground))]"
                  >
                    匹配到即自动删除
                  </span>
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    class="h-8 w-8 p-0 text-[hsl(var(--muted-foreground))] hover:text-rose-600"
                    title="删除这条规则"
                    aria-label="删除这条规则"
                    @click="removeTaskWordRow(idx)"
                  >
                    <Trash2 class="h-3.5 w-3.5" />
                  </Button>
                </div>

                <div class="flex flex-wrap items-center gap-2">
                  <Button type="button" variant="outline" size="sm" class="h-7 text-[11px]" @click="addTaskWordRow">
                    <Plus class="mr-1 h-3 w-3" />
                    添加一条纠正规则
                  </Button>
                  <span v-if="!taskWordRows.length" class="text-[11px] text-[hsl(var(--muted-foreground))]">
                    当前未单独设置，默认沿用全站片名纠正词表。
                  </span>
                </div>
              </div>

              <div v-else class="space-y-1.5">
                <p
                  v-if="taskWordsRawNotice"
                  class="rounded-lg border border-amber-500/30 bg-amber-500/10 px-2.5 py-1.5 text-[11px] text-amber-800 dark:text-amber-200"
                >
                  {{ taskWordsRawNotice }}
                </p>
                <textarea
                  v-model="taskDialog.form.words_replace"
                  rows="3"
                  class="field-input h-auto py-2 font-mono text-xs"
                  placeholder='每行一条「原文字 => 替换文字」，或高级规则列表：[{"rule_type":"replace","pattern":"WEB-DL","replacement":""}]'
                />
                <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                  示例：输入 <code class="rounded bg-[hsl(var(--muted))] px-1 font-mono">WEB-DL =&gt; </code> 可删掉该标签；留空则沿用全站片名纠正。
                </p>
              </div>
            </div>
          </div>
        </div>
      </div>
      <template #footer>
        <Button variant="outline" size="sm" @click="requestCloseTaskDialog">取消</Button>
        <Button size="sm" :disabled="!canWrite || taskDialog.submitting || !!monitorAccountWarning || (!isLocalSourceForm && !taskDialog.sourceForm.account_name.trim())" @click="submitTask">
          <Loader2 v-if="taskDialog.submitting" class="mr-1 h-4 w-4 animate-spin" />
          保存
        </Button>
      </template>
    </MonitorModal>

    <!-- v3.2.0: 真实执行居中确认弹窗（支持立即执行 / 改为先试运行 + 首次覆盖琥珀警告） -->
    <BaseModal
      :open="applyConfirmModal.open"
      title="确认立即执行整理？"
      :subtitle="applyConfirmModal.task ? `任务：${applyConfirmModal.task.name}` : undefined"
      :icon="Zap"
      size="sm"
      z-class="z-[95]"
      @close="closeApplyConfirm"
    >
      <div class="space-y-3 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
        <p>
          将对「<span class="font-medium text-[hsl(var(--foreground))]">{{ applyConfirmModal.task?.name }}</span>」立即执行真实整理（按配置移动/重命名文件并触发后处理）。
        </p>
        <div
          v-if="applyConfirmNeedsReplaceWarn"
          class="flex items-start gap-2 rounded-xl border border-amber-500/45 bg-amber-500/12 px-3 py-2.5 text-amber-800 dark:text-amber-300"
        >
          <TriangleAlert class="mt-0.5 h-4 w-4 shrink-0" />
          <span>
            高风险提醒：该任务从未运行过，且冲突策略为「覆盖（直接替换旧版）」。如不确定目标路径是否符合预期，强烈建议先点击下方「改为先试运行」预览计划。
          </span>
        </div>
      </div>
      <template #footer>
        <Button type="button" variant="outline" size="sm" :disabled="applyConfirmModal.submitting" @click="closeApplyConfirm">
          取消
        </Button>
        <Button
          v-if="canRun"
          type="button"
          variant="outline"
          size="sm"
          :disabled="applyConfirmModal.submitting"
          @click="switchApplyToDryRun"
        >
          <Play class="mr-1 h-3.5 w-3.5" />
          改为先试运行
        </Button>
        <Button
          type="button"
          size="sm"
          class="bg-amber-600 text-white hover:bg-amber-700"
          :disabled="applyConfirmModal.submitting"
          @click="confirmApplyNow"
        >
          <Loader2 v-if="applyConfirmModal.submitting" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
          <Zap v-else class="mr-1 h-3.5 w-3.5" />
          立即执行
        </Button>
      </template>
    </BaseModal>

    <!-- 表单脏态防误关确认弹窗 -->
    <BaseModal
      :open="taskDirtyConfirmOpen"
      title="放弃未保存的改动？"
      size="sm"
      z-class="z-[95]"
      @close="taskDirtyConfirmOpen = false"
    >
      <p class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
        当前监控与整理任务配置已有修改，直接关闭将丢失本次编辑内容。
      </p>
      <template #footer>
        <Button type="button" variant="outline" size="sm" @click="taskDirtyConfirmOpen = false">继续编辑</Button>
        <Button type="button" size="sm" class="bg-rose-600 text-white hover:bg-rose-700" @click="confirmDiscardTaskDialog">放弃并关闭</Button>
      </template>
    </BaseModal>

    <!-- 内嵌立即扫描结果预览弹窗 -->
    <MonitorModal
      :open="scanDialog.visible"
      :title="`扫描结果：${scanDialog.sourceName}`"
      width="max-w-3xl"
      @close="scanDialog.visible = false"
    >
      <div v-if="scanDialog.loading" class="flex items-center justify-center py-12 text-xs text-[hsl(var(--muted-foreground))]">
        <Loader2 class="mr-2 h-4 w-4 animate-spin" />
        正在扫描监控目录，请稍候...
      </div>
      <div v-else-if="scanDialog.result" class="space-y-3 text-xs">
        <div class="flex flex-wrap items-center gap-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] px-3.5 py-2.5">
          <span>目录 <strong>{{ scanDialog.result.dirs_scanned }}</strong></span>
          <span>文件 <strong>{{ scanDialog.result.scanned_files }}</strong></span>
          <span class="text-emerald-600 dark:text-emerald-400">新增 <strong>{{ scanDialog.result.new_files.length }}</strong></span>
          <span class="text-amber-600 dark:text-amber-400">变更 <strong>{{ scanDialog.result.changed_files.length }}</strong></span>
          <span v-if="scanDialog.result.truncated" class="text-rose-500">已达目录上限（部分截断）</span>
        </div>
        <div class="flex items-center gap-2">
          <button
            type="button"
            class="rounded-full px-3 py-1 font-medium cursor-pointer"
            :class="scanDialog.tab === 'new' ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]' : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'"
            @click="scanDialog.tab = 'new'"
          >
            新增文件 ({{ scanDialog.result.new_files.length }})
          </button>
          <button
            type="button"
            class="rounded-full px-3 py-1 font-medium cursor-pointer"
            :class="scanDialog.tab === 'changed' ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]' : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'"
            @click="scanDialog.tab = 'changed'"
          >
            变更文件 ({{ scanDialog.result.changed_files.length }})
          </button>
        </div>
        <div class="max-h-72 overflow-y-auto rounded-xl border border-[hsl(var(--border))] divide-y divide-[hsl(var(--border)/0.6)]">
          <div
            v-if="!(scanDialog.tab === 'new' ? scanDialog.result.new_files : scanDialog.result.changed_files).length"
            class="py-8 text-center text-[hsl(var(--muted-foreground))]"
          >
            暂无记录
          </div>
          <div
            v-for="(item, idx) in (scanDialog.tab === 'new' ? scanDialog.result.new_files : scanDialog.result.changed_files)"
            :key="idx"
            class="flex items-center justify-between gap-2 px-3 py-2"
          >
            <span class="truncate font-mono text-[11px]" :title="item.rel_path || item.name">{{ item.rel_path || item.name }}</span>
            <span class="shrink-0 text-[11px] text-[hsl(var(--muted-foreground))]">{{ formatBytes(item.size || 0) }}</span>
          </div>
        </div>
      </div>
      <template #footer>
        <Button size="sm" variant="outline" @click="scanDialog.visible = false">关闭</Button>
      </template>
    </MonitorModal>

    <OrganizeRunDrawer
      :open="runDrawer.visible"
      :task-id="runDrawer.taskId"
      :task-name="runDrawer.taskName"
      :selected-run-id="runDrawer.selectedRunId"
      @close="closeRunDrawer"
      @changed="loadTasks()"
    />

    <!-- v2.45.5: 监控源目录 / 目标根目录 可视化目录树选择器（BaseModal 统一收口） -->
    <BaseModal
      :open="taskDirPicker.open"
      :title="`选择${taskDirPicker.targetField === 'source_dir' ? '监控源目录' : '目标根目录'}`"
      :subtitle="taskDirPicker.sourceKey ? (taskDirPicker.storageKind === 'local' ? '本地目录' : taskDirPicker.fromCache ? '缓存 0 风控' : '云端实时') : undefined"
      :icon="FolderOpen"
      width="max-w-lg"
      z-class="z-[95]"
      body-class="p-0 flex flex-col"
      @close="taskDirPicker.open = false"
    >
      <template #header-extra>
        <Button
          v-if="taskDirPicker.sourceKey && taskDirPicker.storageKind === 'cloud'"
          type="button"
          size="sm"
          variant="ghost"
          class="h-7 px-2 text-xs"
          :disabled="taskDirPicker.loading"
          title="向网盘实时拉取当前目录最新子文件夹"
          @click="loadTaskDirPickerPath(taskDirPicker.currentPath, true)"
        >
          <RefreshCw class="mr-1 h-3.5 w-3.5" :class="taskDirPicker.loading ? 'animate-spin' : ''" />
          实时刷新
        </Button>
      </template>

            <!-- 多本地根目录切换 -->
            <div
              v-if="taskDirPicker.storageKind === 'local' && taskDirPicker.localSources.length > 1"
              class="flex flex-wrap items-center gap-1.5 border-b border-[hsl(var(--border)/0.6)] bg-[hsl(var(--muted)/0.2)] px-4 py-2 text-xs"
            >
              <span class="text-[hsl(var(--muted-foreground))]">本地根目录：</span>
              <button
                v-for="ls in taskDirPicker.localSources"
                :key="ls.source_key"
                type="button"
                class="rounded-md px-2 py-0.5 font-mono text-[11px] transition-colors cursor-pointer"
                :class="
                  ls.source_key === taskDirPicker.sourceKey
                    ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]'
                    : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
                "
                @click="switchTaskDirPickerLocalSource(ls.source_key)"
              >
                {{ ls.root_path || ls.label }}
              </button>
            </div>

            <!-- 面包屑 -->
            <div class="flex flex-wrap items-center gap-1 border-b border-[hsl(var(--border)/0.6)] bg-[hsl(var(--muted)/0.25)] px-4 py-2 text-xs">
              <template v-for="(crumb, idx) in taskDirPickerBreadcrumbs" :key="crumb.path">
                <ChevronRight v-if="idx > 0" class="h-3.5 w-3.5 shrink-0 text-[hsl(var(--muted-foreground))]" />
                <button
                  type="button"
                  class="rounded px-1.5 py-0.5 font-mono transition-colors hover:bg-[hsl(var(--muted))] cursor-pointer"
                  :class="idx === taskDirPickerBreadcrumbs.length - 1 ? 'font-semibold text-[hsl(var(--foreground))]' : 'text-[hsl(var(--muted-foreground))]'"
                  @click="loadTaskDirPickerPath(crumb.path, false)"
                >
                  {{ crumb.label }}
                </button>
              </template>
            </div>

            <div class="flex-1 overflow-y-auto p-3">
              <div
                v-if="taskDirPicker.error"
                class="mb-2 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-500/35 bg-amber-500/10 px-3 py-2 text-xs text-amber-700 dark:text-amber-300"
              >
                <span class="min-w-0 flex-1">{{ taskDirPicker.error }}</span>
                <Button
                  v-if="resolveQuickFixForError(taskDirPicker.error).fixPath"
                  type="button"
                  size="sm"
                  variant="outline"
                  class="h-6 shrink-0 rounded-md border-amber-500/40 bg-[hsl(var(--background)/0.85)] px-2 text-[11px]"
                  @click="jumpToQuickFix(resolveQuickFixForError(taskDirPicker.error).fixPath)"
                >
                  {{ resolveQuickFixForError(taskDirPicker.error).fixLabel }} →
                </Button>
              </div>
              <div v-if="taskDirPicker.loading" class="flex items-center justify-center gap-2 py-10 text-xs text-[hsl(var(--muted-foreground))]">
                <Loader2 class="h-4 w-4 animate-spin" />
                正在加载目录...
              </div>
              <div v-else-if="!taskDirPicker.items.length" class="py-10 text-center text-xs text-[hsl(var(--muted-foreground))]">
                当前目录下没有子文件夹，可直接点击下方「选择当前目录」。
              </div>
              <div v-else class="space-y-1">
                <div
                  v-for="item in taskDirPicker.items"
                  :key="item.path"
                  class="group flex items-center justify-between gap-2 rounded-xl px-3 py-2 text-xs transition-colors hover:bg-[hsl(var(--muted)/0.6)]"
                >
                  <button
                    type="button"
                    class="flex min-w-0 flex-1 items-center gap-2 text-left cursor-pointer"
                    @click="loadTaskDirPickerPath(item.path, false)"
                  >
                    <Folder class="h-4 w-4 shrink-0 text-amber-500" />
                    <span class="truncate font-medium text-[hsl(var(--foreground))]">{{ item.name }}</span>
                  </button>
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    class="h-7 shrink-0 px-2 text-[11px] opacity-80 group-hover:opacity-100"
                    @click="confirmTaskDirPicker(item.path)"
                  >
                    选此项
                  </Button>
                </div>
              </div>
            </div>

      <template #footer>
        <div class="flex w-full items-center justify-between gap-2">
          <div class="min-w-0 truncate font-mono text-[11px] text-[hsl(var(--muted-foreground))]" :title="taskDirPicker.currentPath">
            当前：{{ taskDirPicker.currentPath }}
          </div>
          <div class="flex shrink-0 items-center gap-2">
            <Button type="button" size="sm" variant="outline" @click="taskDirPicker.open = false">取消</Button>
            <Button type="button" size="sm" :disabled="!taskDirPicker.sourceKey" @click="confirmTaskDirPicker()">
              选择当前目录
            </Button>
          </div>
        </div>
      </template>
    </BaseModal>
  </div>
</template>
