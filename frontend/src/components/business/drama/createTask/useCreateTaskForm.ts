import { episodeOrder, fetchTMDBConfig, type EpisodeOrder } from '@/api/tmdb'
import { ref, reactive, computed, watch, nextTick, onBeforeUnmount, inject, type InjectionKey } from 'vue'
import { previewShare, previewShareBatch, browseDrive } from '@/api/tasks'
import { fetchCategoryRules, fetchEpisodeMode, fetchMonitorSources, fetchOrganizeTasks } from '@/api/monitorOrganize'
import type { CategoryRules, MonitorSourceItem, OrganizeTaskItem } from '@/types/monitorOrganize'
import type { TaskSuggestionItem } from '@/types/resourceSearch'
import type { ResourceSearchAction } from '@/components/business/drama/ResourceSearchDialog.vue'
import type { SharePreviewTransferSelectedPayload } from '@/components/business/drama/SharePreviewDialog.vue'
import { searchTMDB, fetchTMDBDetail } from '@/api/media'
import { fetchDramaQualityPolicy } from '@/api/systemSettings'
import { useToast } from '@/composables/useToast'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { useUiPreferences } from '@/composables/useUiPreferences'
import { useCreateTaskMutation, useUpdateTaskMutation, useCheckTaskShareUrlsMutation, useActivateTaskShareUrlMutation } from '@/hooks/mutations/tasks'
import { useDriveAccountsQuery, usePluginsQuery } from '@/hooks/queries/extensions'
import { useSyncTasksQuery } from '@/hooks/queries/sync'
import { useMagicRegexQuery } from '@/hooks/queries/tasks'
import { useNamingCenterAdvancedQuery } from '@/hooks/queries/settings'
import { detectDriveTypeByUrl, DRIVE_TYPE_LABELS } from '@/utils/driveType'
import { buildSubdirShareurl, hasShareDirectory } from '@/utils/shareUrl'
import { parseServerDate } from '@/lib/datetime'
import { extractErrorMessage } from '@/lib/driveAuth'
import type { DramaTaskPreset } from '@/types/dramaLauncher'
import type { TaskItem, SharePreviewItem, SharePreviewBatchItem, DriveBrowseItem, TaskShareUrlItem } from '@/types/tasks'
import type { TMDBBrief } from '@/types/media'
import {
  buildSavepathAutoMeta,
  normalizeSavepath,
  recommendDramaSavepaths,
  resolveEffectiveSavepathMode,
  type SavepathAutoMeta,
  type SavepathCandidate,
  type SavepathRecommendMode,
} from './savepathRecommend'
import {
  computeEffectiveDriveOrderPills,
  extractRunweekFromTmdbDetail,
  extractShareUrlFromPastedText,
  getTmdbPoster,
  getTmdbTitle,
  getTmdbYear,
  mergeShareurlPasscode,
  statusClass,
  statusLabel,
  stripShareurlSubdir,
  type EffectiveDriveOrderPill,
} from './createTaskHelpers'
export { computeEffectiveDriveOrderPills, type EffectiveDriveOrderPill }

export interface CreateTaskSheetProps {
  open: boolean
  editTask?: TaskItem & Partial<EpisodeOrder>
  presetTmdb?: DramaTaskPreset | null
}

export type CreateTaskSheetEmit = {
  (e: 'close'): void
  (e: 'run-once', payload: Record<string, any>): void
}

export function useCreateTaskForm(props: CreateTaskSheetProps, emit: CreateTaskSheetEmit) {
  const { toast } = useToast()
  const { confirm: confirmDialog } = useConfirmDialog()
  const { prefs: uiPrefs, patchPrefs: patchUiPrefs } = useUiPreferences()
  const createMutation = useCreateTaskMutation()
  const updateMutation = useUpdateTaskMutation()
  const checkShareUrlsMutation = useCheckTaskShareUrlsMutation()
  const activateShareUrlMutation = useActivateTaskShareUrlMutation()
  const { data: accountsData } = useDriveAccountsQuery()
  const { data: syncTasksData } = useSyncTasksQuery()
  const { data: pluginsData } = usePluginsQuery()
  const { data: magicRegexData } = useMagicRegexQuery()
  const { data: namingCenterData } = useNamingCenterAdvancedQuery()
  const namingCenterLoaded = computed(() => namingCenterData.value !== undefined)
  const customNamingTemplates = computed(() => namingCenterData.value?.custom_naming_templates || [])

  const plugins = computed(() =>
    (pluginsData.value || []).filter((p) => p.enabled && p.task_config_fields && p.task_config_fields.length > 0),
  )

  const activeAccounts = computed(() =>
    (accountsData.value || []).filter((a) => {
      if (!a.enabled || a.runtime_status !== 'active') return false
      const r = String(a.account_role || 'standalone').trim().toLowerCase()
      return r !== 'sub_player' && r !== 'cas_backup'
    }),
  )
  const syncTasksLoaded = computed(() => syncTasksData.value !== undefined)
  const syncTasks = computed(() => syncTasksData.value || [])
  const validSyncTaskUidSet = computed(() => new Set(syncTasks.value.map((s) => String(s.uid || '').trim()).filter(Boolean)))

  function isSyncTaskMissing(uid: string): boolean {
    if (!syncTasksLoaded.value) return false
    return !validSyncTaskUidSet.value.has(String(uid || '').trim())
  }

  function removeSyncTask(uid: string) {
    state.sync_task_uids = state.sync_task_uids.filter((u) => u !== uid)
  }

  function clearSyncTasks() {
    state.sync_task_uids = []
  }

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
    episodeOrder: episodeOrder(),
    tmdb_media_type: 'tv' as 'tv' | 'movie',
    pattern: '',
    replace: '',
    custom_naming_template_id: '',
    ignore_extension: true,
    variety_episode_mode: '' as '' | 'slot' | 'per_file' | 'per_period' | 'tmdb_season',
    variety_extra_policy: '' as '' | 'same_season' | 'season00' | 'exclude',
    exclude_keywords_text: '',
    tmdb_season_skip_unmatched: false,
    runweek_mode: 'manual' as 'auto' | 'manual',
    runweek: [] as number[],
    enddate: '',
    enabled: true,
    auto_update_115_shareurl: true,
    auto_search_enabled: true,
    auto_search_keep_manual: false,
    auto_search_trigger: 'when_outdated' as 'both' | 'on_missing' | 'scheduled' | 'when_outdated',
    auto_search_min_interval_minutes: 180,
    dynamic_search_each_run: true,
    magnet_fallback_enabled: true,
    dedup_library_episodes: true,
    allow_multi_version_coexist: false,
    multi_version_label: '',
    auto_season_subdir: false,
    season_folder_template: '',
    only_after_season: null as number | null,
    only_after_episode: null as number | null,
    auto_delete_on_complete: false,
    sync_task_uids: [] as string[],
    sort_index: 1 as number | null,
    startfid: '',
    update_subdir: '',
    update_subdir_resave_mode: 'none' as 'none' | 'resave' | 'resave_all',
    quality_override: 'inherit' as 'inherit' | 'custom' | 'disabled',
    quality_mode: 'wait_then_upgrade' as 'fast' | 'wait_quality' | 'upgrade' | 'wait_then_upgrade',
    quality_target: '4k' as '720p' | '1080p' | '4k',
    quality_cutoff: '4k' as '720p' | '1080p' | '4k',
    quality_wait_max_hours: 10,
    quality_wait_cutoff_time: '19:30',
    quality_hdr_preference: 'any' as 'any' | 'prefer_hdr_dv' | 'exclude_dv_only',
    quality_block_cam_ts: true,
    quality_max_file_size_gb: 0,
    addition: {} as Record<string, Record<string, any>>,
  })

  watch([() => state.tmdb_id, () => state.tmdb_media_type], () => {
    state.episodeOrder = episodeOrder()
  }, { flush: 'sync' })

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
  let startfidRequest = 0

  // UI state
  const advancedOpen = ref(false)
  const qualityPolicyOpen = ref(false)
  const fixedShareLinkOpen = ref(false)
  const sourceMode = ref<'auto' | 'manual'>('auto')
  const submitting = ref(false)
  const globalQualityPolicy = ref<Record<string, any> | null>(null)

  const hasEnabled115Account = computed(() =>
    (accountsData.value || []).some((a) => {
      if (!a.enabled || String(a.drive_type || '').toLowerCase() !== '115') return false
      const r = String(a.account_role || 'standalone').trim().toLowerCase()
      return r !== 'sub_player' && r !== 'cas_backup'
    }),
  )

  const effectiveDriveOrderPills = computed(() =>
    computeEffectiveDriveOrderPills(
      accountsData.value || [],
      Boolean(state.magnet_fallback_enabled && hasEnabled115Account.value),
    ),
  )

  const qualitySummaryPillText = computed(() => {
    const modeMap: Record<string, string> = {
      fast: '极速直存',
      wait_quality: '等待高画质',
      upgrade: '先存后洗版',
      wait_then_upgrade: '等待+洗版',
    }
    const qMap: Record<string, string> = { '4k': '4K', '1080p': '1080P', '720p': '720P' }
    if (state.quality_override === 'disabled') {
      return '画质策略：已停用（极速直存）'
    }
    if (state.quality_override === 'custom') {
      const m = modeMap[state.quality_mode] || '等待+洗版'
      const t = qMap[state.quality_target] || '4K'
      return `画质策略：自定义 · ${m} · 目标 ${t}`
    }
    const gp = globalQualityPolicy.value
    if (gp && gp.enabled) {
      const profKey = state.tmdb_media_type === 'movie' ? 'movie' : 'tv'
      const prof = gp.profiles?.[profKey] || gp.defaults || {}
      const m = modeMap[String(prof.mode || gp.defaults?.mode || 'wait_then_upgrade')] || '等待+洗版'
      const t = qMap[String(prof.target_quality || gp.defaults?.target_quality || '4k').toLowerCase()] || '4K'
      return `画质策略：跟随全局（${m} · 目标 ${t}）`
    }
    return '画质策略：跟随全局（默认极速直存）'
  })

  function openQualityPolicyPanel() {
    advancedOpen.value = true
    qualityPolicyOpen.value = true
  }

  function switchSourceMode(mode: 'auto' | 'manual') {
    if (sourceMode.value === mode) return
    sourceMode.value = mode
    if (mode === 'manual') {
      state.dynamic_search_each_run = false
      state.auto_update_115_shareurl = false
      state.auto_search_keep_manual = true
      state.auto_search_trigger = 'on_missing'
    } else {
      state.dynamic_search_each_run = true
      state.auto_search_keep_manual = false
      state.auto_search_enabled = true
      state.auto_update_115_shareurl = true
      if (state.auto_search_trigger === 'on_missing') {
        state.auto_search_trigger = 'when_outdated'
      }
    }
  }

  function normalizeMainShareurlInput() {
    const cleaned = extractShareUrlFromPastedText(state.shareurl)
    if (cleaned !== state.shareurl) {
      state.shareurl = cleaned
    }
  }

  function clearLegacyShareLinks() {
    state.shareurl = ''
    backupLinks.value = []
    backupOpen.value = false
    toast.info('已清空旧链接，保存后将完全按全自动托管搜源追更')
  }

  watch(
    () => props.open,
    (opened) => {
      if (opened && !globalQualityPolicy.value) {
        void fetchDramaQualityPolicy()
          .then((res) => {
            globalQualityPolicy.value = res as any
          })
          .catch(() => {
            globalQualityPolicy.value = null
          })
      }
    },
    { immediate: true },
  )

  // Auto-preview state
  const previewHint = ref('')
  const mainBatchPreview = ref<SharePreviewBatchItem | null>(null)
  const autoPreviewTimer = ref<any>(null)
  const autoLocateRunId = ref(0)
  // 完整链接保留各网盘的目录定位（hash、路径或查询参数），同一分享的不同目录独立识别。
  const mainShare = computed(() => extractShareUrlFromPastedText(state.shareurl))
  const previewAccount = computed(() => state.account_choice === '__AUTO__' ? null : state.account_choice)
  type MainShareSource = { shareurl: string; account_name: string | null }
  type AutoTitlePriority = 'preview' | 'resource' | 'identified'
  let autoIdentifiedSource: (MainShareSource & {
    title?: string
    autoTitlePriority?: AutoTitlePriority
    tmdb_id?: number
    media_type?: 'movie' | 'tv'
    savepath?: string
  }) | null = null
  let suppressedAutoIdentifyUrl = ''
  let runweekRequest = 0
  const savepathRecommendRunId = ref(0)
  const recommendingSavepath = ref(false)
  let pinnedMainUrl = ''
  function invalidateMainPreview() {
    autoLocateRunId.value++
    backupChecking.value = false
    previewHint.value = ''
    mainBatchPreview.value = null
  }

  function setMainUrl(url: string, selected = true) {
    // 手选目录（含回根）必须取消自动下钻。重复选中同一资源则继续等待原来的识别。
    if (selected || url !== mainShare.value) {
      if (autoPreviewTimer.value) clearTimeout(autoPreviewTimer.value)
      invalidateMainPreview()
    }
    pinnedMainUrl = selected ? url : ''
    state.shareurl = url
  }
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
    directorySelected?: boolean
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
      example: '在「系统设置 → 识别与命名 → 3. 分版与特别篇」修改一次，追剧任务与监控整理同时生效。',
      desc: '留空自动读取全局综艺集号与加更策略；普通电视剧完全不受影响。',
    },
    tmdb_season: {
      title: 'TMDB 全季与特别篇精准对齐（tmdb_season · 推荐大综艺）',
      example: '2026-10-10 第1期上 → S04E01 · 2026-10-10 第1期上纯享 → S00E134（需已关联 TMDB）',
      desc: '拉取 TMDB 全季分集（含 Season 0 特别篇），按播出日期、期号、上下部与标题精准匹配绝对集号；未匹配或模糊文件保持原名防错号。',
    },
    slot: {
      title: 'Emby 槽位编号（slot · 推荐综艺）',
      example: '第3期上 → S01E0301 · 第3期下 → S01E0310 · 抢鲜版 → S01E0330 · 加更版 → S01E0340 · 先导片 → S01E0001',
      desc: '期号 × 100 + 档位偏移，与监控整理使用完全相同的 4 位槽位公式，乱序补发绝不错位、Emby 独立展示不折叠。',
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
  const globalEpisodeMode = ref<string>('per_period')
  const effectiveVarietyEpisodeMode = computed(() => state.variety_episode_mode || globalEpisodeMode.value || 'per_period')

  function parseExcludeKeywordsText(raw: string): string[] {
    const out: string[] = []
    const seen = new Set<string>()
    for (const part of String(raw || '').split(/[\r\n,，、]+/)) {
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

  const activeVarietyDesc = computed(() => DRAMA_VARIETY_MODE_DESC[state.variety_episode_mode] || DRAMA_VARIETY_MODE_DESC[''])
  const hasCustomNamingOverride = computed(() =>
    Boolean(
      state.custom_naming_template_id.trim()
      || state.pattern.trim()
      || state.replace.trim()
      || state.variety_episode_mode
      || state.variety_extra_policy,
    ),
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
    for (const tpl of customNamingTemplates.value) {
      opts.push({
        value: `tpl:${tpl.id}`,
        label: `✨ 自定义模板：${tpl.name}`,
        desc: `套用「系统设置 → 识别与命名中心 → 我的自定义模板方案」中的「${tpl.name}」（剧集与电影同步生效）。`,
        example: `剧集：${tpl.tv_template} ｜ 电影：${tpl.movie_template}`,
      })
    }
    const curTplId = state.custom_naming_template_id.trim()
    if (curTplId && !customNamingTemplates.value.some((t) => t.id === curTplId)) {
      opts.push({
        value: `tpl:${curTplId}`,
        label: namingCenterLoaded.value
          ? '✨ 自定义模板（已删除 · 将跟随全站默认）'
          : '✨ 自定义模板（加载中...）',
        desc: namingCenterLoaded.value
          ? '原引用的自定义模板已在「识别与命名中心」被删除；执行与分享预览将自动安全回退全站默认，也可在此重新选择其他方案。'
          : '正在加载自定义模板方案详情...',
        example: '',
      })
    }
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
      label: '自定义正则筛选 / 改名（仅当前任务 · 高级）',
      desc: '仅适用于当前追剧任务（不影响全局及其他任务）；适合一次性按正则筛选文件（替换留空=只筛不改名）或特殊命名捕获改名，常规多任务复用请直接选上方自定义模板。',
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
    const tplId = String(state.custom_naming_template_id || '').trim()
    if (p || r) {
      const idx = selectedRuleIdx.value
      unifiedNamingChoice.value = idx > 0 ? `rule:${idx}` : 'custom_regex'
      return
    }
    if (tplId) {
      unifiedNamingChoice.value = `tpl:${tplId}`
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
      state.custom_naming_template_id = ''
      state.pattern = ''
      state.replace = ''
      state.variety_episode_mode = ''
      state.variety_extra_policy = ''
      return
    }
    if (val === 'variety') {
      state.custom_naming_template_id = ''
      state.pattern = ''
      state.replace = ''
      return
    }
    if (val.startsWith('tpl:')) {
      state.custom_naming_template_id = val.slice(4).trim()
      state.pattern = ''
      state.replace = ''
      state.variety_episode_mode = ''
      state.variety_extra_policy = ''
      return
    }
    if (val === 'custom_regex') {
      state.custom_naming_template_id = ''
      state.variety_episode_mode = ''
      state.variety_extra_policy = ''
      return
    }
    if (val.startsWith('rule:')) {
      const idx = Number(val.slice(5))
      const rule = builtinRules.value[idx]
      if (rule) {
        state.custom_naming_template_id = ''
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
    () => [props.open, props.editTask?.id, magicRegexData.value?.rules?.length, customNamingTemplates.value.length] as const,
    ([isOpen]) => {
      if (isOpen) {
        syncUnifiedNamingChoice()
        fetchEpisodeMode()
          .then((res) => {
            if (res?.mode) globalEpisodeMode.value = res.mode
          })
          .catch(() => {})
      }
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
  const initialFormSnapshot = ref('')

  // v2.41.3 / v2.61.2 / Phase 5-2: 保存路径双策略（优先级：本次手选 > 后端用户偏好 > 智能初值；智能初值绝不写入持久化偏好）
  const SAVEPATH_PREF_STORAGE_KEY = 'casx:drama_savepath_mode'
  function loadStoredSavepathModePref(): SavepathRecommendMode | null {
    const serverPref = uiPrefs.drama_savepath_mode
    if (serverPref === 'transfer' || serverPref === 'library') return serverPref
    try {
      const raw = localStorage.getItem(SAVEPATH_PREF_STORAGE_KEY)
      if (raw === 'library' || raw === 'transfer') return raw
    } catch {
      // ignore
    }
    return null
  }
  const manualSavepathMode = ref<SavepathRecommendMode | null>(null)
  const savepathModePref = ref<SavepathRecommendMode>(loadStoredSavepathModePref() || 'transfer')
  const savepathFallbackReason = ref('')
  const savepathCandidates = ref<{
    transfer: SavepathCandidate | null
    library: SavepathCandidate | null
  }>({ transfer: null, library: null })
  const appliedSavepathAuto = ref<(SavepathAutoMeta & { preferred_mode?: SavepathRecommendMode }) | null>(null)

  function clearTransientDialogState() {
    autoIdentifiedSource = null
    suppressedAutoIdentifyUrl = ''
    runweekRequest++
    resetStartfidPicker()
    invalidateMainPreview()
    if (autoPreviewTimer.value) {
      clearTimeout(autoPreviewTimer.value)
      autoPreviewTimer.value = null
    }
    savepathRecommendRunId.value += 1
    recommendingSavepath.value = false
    pinnedMainUrl = ''
    backupPreviewVisible.value = false
    backupPreviewRow.value = null
    backupPreviewUrl.value = ''
    expandedPlugins.value = new Set()
    manualSavepathMode.value = null
    savepathFallbackReason.value = ''
    savepathCandidates.value = { transfer: null, library: null }
    appliedSavepathAuto.value = null
  }

  onBeforeUnmount(clearTransientDialogState)

  watch(
    () => [props.open, props.editTask, props.presetTmdb] as const,
    ([open, task, preset]) => {
      if (!open) {
        initializedFormKey.value = ''
        initialFormSnapshot.value = ''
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
        if (state.tmdb_id && state.tmdb_media_type === 'tv') state.episodeOrder = episodeOrder(task)
        state.pattern = task.pattern || ''
        state.replace = task.replace || ''
        state.ignore_extension = task.ignore_extension
        state.sort_index = task.sort_index ?? null
        state.startfid = task.startfid || ''
        state.update_subdir = task.update_subdir || ''
        state.enddate = task.enddate || ''
        state.enabled = task.enabled
        const hasExistingLinks = Boolean(String(task.shareurl || '').trim() || (task.shareurls && task.shareurls.length > 0))
        // 编辑存量老任务默认 false，严禁擅自篡改存量语义
        state.dynamic_search_each_run = Boolean((task.extra as any)?.dynamic_search_each_run)
        state.magnet_fallback_enabled = Boolean((task.extra as any)?.magnet_fallback_enabled)
        const autoSearchRaw = (task.extra as any)?.auto_search || {}
        const legacyAutoUpdate = Boolean(autoSearchRaw.enabled) && Boolean(autoSearchRaw.trigger) && autoSearchRaw.trigger !== 'on_missing'
        state.auto_search_enabled = Boolean(autoSearchRaw.enabled)
        state.auto_search_keep_manual = Boolean((autoSearchRaw.keep_manual ?? (task.shareurl && !('dynamic_search_each_run' in (task.extra || {})))) || (task.extra && 'selected_fids' in task.extra))
        state.auto_search_trigger = (
          autoSearchRaw.trigger || (hasExistingLinks && !state.dynamic_search_each_run ? 'on_missing' : 'both')
        ) as any
        state.auto_update_115_shareurl = Boolean(
          task.extra?.auto_update_115_shareurl ?? (state.dynamic_search_each_run || !hasExistingLinks || legacyAutoUpdate),
        )
        state.auto_search_min_interval_minutes =
          autoSearchRaw.min_interval_minutes !== undefined && autoSearchRaw.min_interval_minutes !== null
            ? Number(autoSearchRaw.min_interval_minutes)
            : 180
        fixedShareLinkOpen.value = hasExistingLinks
        sourceMode.value = !state.auto_search_keep_manual && (state.dynamic_search_each_run || state.auto_search_enabled || !hasExistingLinks) ? 'auto' : 'manual'
        state.dedup_library_episodes = (task.extra as any)?.dedup_library_episodes !== false
        state.allow_multi_version_coexist = Boolean((task.extra as any)?.allow_multi_version_coexist)
        state.multi_version_label = String((task.extra as any)?.multi_version_label || '').trim()
        state.auto_season_subdir = Boolean((task.extra as any)?.auto_season_subdir)
        state.season_folder_template = String((task.extra as any)?.season_folder_template || '').trim()
        state.variety_episode_mode = (String((task.extra as any)?.variety_episode_mode || '') as any) || ''
        state.variety_extra_policy = (String((task.extra as any)?.variety_extra_policy || '') as any) || ''
        const rawExcludeKws = (task.extra as any)?.exclude_keywords
        state.exclude_keywords_text = Array.isArray(rawExcludeKws)
          ? rawExcludeKws.map((x: any) => String(x || '').trim()).filter(Boolean).join(', ')
          : typeof rawExcludeKws === 'string'
            ? rawExcludeKws
            : ''
        state.tmdb_season_skip_unmatched = (task.extra as any)?.tmdb_season_skip_unmatched === true
        state.custom_naming_template_id = String((task.extra as any)?.custom_naming_template_id || '').trim()
        syncUnifiedNamingChoice()
        const rawOnlyAfterSeason = (task.extra as any)?.only_after_season
        state.only_after_season = rawOnlyAfterSeason != null && Number(rawOnlyAfterSeason) > 0 ? Number(rawOnlyAfterSeason) : null
        const rawOnlyAfter = (task.extra as any)?.only_after_episode
        state.only_after_episode = rawOnlyAfter != null && Number(rawOnlyAfter) > 0 ? Number(rawOnlyAfter) : null
        state.auto_delete_on_complete = Boolean((task.extra as any)?.auto_delete_on_complete)
        state.update_subdir_resave_mode = String(task.extra?.update_subdir_resave_mode || 'none') as any
        const qpRaw = (task.extra as any)?.quality_policy || {}
        const qpOv = String(qpRaw?.override || 'inherit').trim().toLowerCase()
        state.quality_override = (qpOv === 'custom' || qpOv === 'disabled' ? qpOv : 'inherit') as 'inherit' | 'custom' | 'disabled'
        state.quality_mode = (['fast', 'wait_quality', 'upgrade', 'wait_then_upgrade'].includes(String(qpRaw?.mode || ''))
          ? String(qpRaw.mode)
          : 'wait_then_upgrade') as any
        state.quality_target = (['720p', '1080p', '4k'].includes(String(qpRaw?.target_quality || ''))
          ? String(qpRaw.target_quality)
          : '4k') as any
        state.quality_cutoff = (['720p', '1080p', '4k'].includes(String(qpRaw?.cutoff_quality || ''))
          ? String(qpRaw.cutoff_quality)
          : '4k') as any
        state.quality_wait_max_hours = qpRaw?.wait_max_hours != null && Number.isFinite(Number(qpRaw.wait_max_hours))
          ? Math.max(0, Math.min(72, Math.round(Number(qpRaw.wait_max_hours))))
          : 10
        state.quality_wait_cutoff_time = typeof qpRaw?.wait_cutoff_time === 'string' ? qpRaw.wait_cutoff_time : '19:30'
        state.quality_hdr_preference = (['any', 'prefer_hdr_dv', 'exclude_dv_only'].includes(String(qpRaw?.hdr_preference || ''))
          ? String(qpRaw.hdr_preference)
          : 'any') as any
        state.quality_block_cam_ts = qpRaw?.block_cam_ts !== undefined ? Boolean(qpRaw.block_cam_ts) : true
        state.quality_max_file_size_gb = qpRaw?.max_file_size_gb != null && Number.isFinite(Number(qpRaw.max_file_size_gb))
          ? Math.max(0, Math.min(500, Number(qpRaw.max_file_size_gb)))
          : 0
        qualityPolicyOpen.value = false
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
        const rawSavedSyncUids = Array.isArray(task.sync_task_uids) ? task.sync_task_uids.map((u: any) => String(u || '').trim()).filter(Boolean) : []
        const savedSyncUids = syncTasksLoaded.value
          ? rawSavedSyncUids.filter((uid) => validSyncTaskUidSet.value.has(uid))
          : rawSavedSyncUids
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
        backupInput.value = ''
        preferredAccountPicker.value = ''
        nextTick(() => {
          isInitializing.value = false
        })
      } else {
        resetForm()
        if (preset) {
          state.taskname = preset.taskname || ''
          if (preset.shareurl) {
            state.shareurl = extractShareUrlFromPastedText(String(preset.shareurl))
            sourceMode.value = 'manual'
            state.dynamic_search_each_run = false
            state.auto_search_trigger = 'on_missing'
          }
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
        nextTick(() => {
          if (preset && (preset.tmdb_id || String(preset.taskname || '').trim())) {
            triggerAutoFillSavepath(false)
          }
        })
      }
      previewItems.value = []
      previewError.value = ''
      previewTotal.value = 0
      mainBatchPreview.value = null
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
      syncUnifiedNamingChoice()
      initialFormSnapshot.value = buildTaskFormSnapshot()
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
    state.episodeOrder = episodeOrder()
    state.pattern = ''
    state.replace = ''
    state.custom_naming_template_id = ''
    state.ignore_extension = true
    state.runweek_mode = 'manual'
    state.runweek = []
    state.enddate = ''
    state.enabled = true
    state.auto_update_115_shareurl = true
    state.auto_search_enabled = true
    state.auto_search_keep_manual = false
    state.auto_search_trigger = 'when_outdated'
    state.auto_search_min_interval_minutes = 180
    state.dynamic_search_each_run = true
    state.magnet_fallback_enabled = true
    fixedShareLinkOpen.value = false
    sourceMode.value = 'auto'
    state.dedup_library_episodes = true
    state.allow_multi_version_coexist = false
    state.multi_version_label = ''
    state.auto_season_subdir = false
    state.season_folder_template = ''
    state.variety_episode_mode = ''
    state.variety_extra_policy = ''
    state.exclude_keywords_text = ''
    state.tmdb_season_skip_unmatched = false
    unifiedNamingChoice.value = 'default'
    state.only_after_season = null
    state.only_after_episode = null
    state.auto_delete_on_complete = false
    state.sync_task_uids = []
    state.sort_index = 1
    state.startfid = ''
    state.update_subdir = ''
    state.update_subdir_resave_mode = 'none'
    state.quality_override = 'inherit'
    state.quality_mode = 'wait_then_upgrade'
    state.quality_target = '4k'
    state.quality_cutoff = '4k'
    state.quality_wait_max_hours = 10
    state.quality_wait_cutoff_time = '19:30'
    state.quality_hdr_preference = 'any'
    state.quality_block_cam_ts = true
    state.quality_max_file_size_gb = 0
    state.addition = {}
    advancedOpen.value = false
    qualityPolicyOpen.value = false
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

  function appendBackupLinks(urls: string[], selected = new Set<string>()): number {
    const used = usedLinkSet()
    let added = 0
    let skippedDup = 0
    let skippedLimit = 0
    const addedRows: BackupLinkRow[] = []
    for (const raw of urls) {
      const url = String(raw || '').trim()
      if (!url) continue
      if (used.has(url)) {
        skippedDup += 1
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
    if (skippedLimit) toast.error(`备用链接最多 ${MAX_BACKUP_LINKS} 个，已跳过 ${skippedLimit} 个`)
    if (added) {
      backupOpen.value = true
      toast.success(`已添加 ${added} 个备用链接`)
      // 与主链接一致：新增后自动定位到实际文件夹（若用户在预览详情已手动选定子目录则尊重所选目录）
      for (const row of addedRows) {
        if (!selected.has(row.url) && !hasShareDirectory(row.url)) {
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
      if (!usablePreview(row)) return url
      const fid = autoDrillSubdirFid(row)
      if (fid) resolved = getShareurl(url, { fid })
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
    row.directorySelected = false
    row.locating = true
    try {
      const resolved = await resolveShareurlFolder(origin)
      // 定位期间该行可能已被删除或链接被改，仅在仍存在且未变时写回
      if (!backupLinks.value.includes(row) || row.url !== origin || row.directorySelected) return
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

  /** 备用链接手工编辑完成：去重校验后重置状态 */
  function onBackupUrlEdited(index: number, previous: string) {
    const row = backupLinks.value[index]
    if (!row) return
    const url = extractShareUrlFromPastedText(row.url)
    row.url = url
    if (!url) {
      row.url = previous
      return
    }
    if (url === previous) return
    const duplicated = [extractShareUrlFromPastedText(state.shareurl), ...backupLinks.value.filter((_x, i) => i !== index).map((x) => x.url)]
      .filter(Boolean)
      .includes(url)
    if (duplicated) {
      toast.error('该链接已存在')
      row.url = previous
      return
    }
    row.status = 'unknown'
    row.reason = null
    row.last_checked_at = null
  }

  function addBackupFromInput() {
    const url = extractShareUrlFromPastedText(backupInput.value)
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
    setMainUrl(row.url)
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
    if (!checkShareDrive(row.url)) return
    if (taskId > 0 && persisted && !driveMismatch(row.url, props.editTask?.account_name || '__AUTO__')) {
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
  function onPickBackupFolder(payload: { shareurl?: string; root: boolean; pdir_fid?: string; name?: string }) {
    const row = backupPreviewRow.value
    if (!row || !backupLinks.value.includes(row)) {
      backupPreviewVisible.value = false
      return
    }
    const baseUrl = row.url.trim()
    const nextUrl = payload.shareurl || selectedDirectoryUrl(baseUrl, payload)
    if (!nextUrl) return
    row.directorySelected = true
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
    ...state.episodeOrder,
    account_name: state.account_choice !== '__AUTO__' ? state.account_choice : null,
    variety_episode_mode: state.variety_episode_mode || null,
    variety_extra_policy: state.variety_extra_policy || null,
    custom_naming_template_id: state.custom_naming_template_id.trim() || null,
    exclude_keywords: parseExcludeKeywordsText(state.exclude_keywords_text),
    tmdb_season_skip_unmatched:
      effectiveVarietyEpisodeMode.value === 'tmdb_season' ? Boolean(state.tmdb_season_skip_unmatched) : false,
    allow_archives: Boolean(state.auto_unarchive_enable),
  }))

  function matchesMainShare(source: MainShareSource) {
    return source.shareurl === mainShare.value && source.account_name === previewAccount.value
  }

  function canAutoIdentify() {
    return sourceMode.value === 'manual' && !isEditing.value && !state.tmdb_id
      && mainShare.value !== suppressedAutoIdentifyUrl
  }

  function currentShareSource(): MainShareSource {
    return { shareurl: mainShare.value, account_name: previewAccount.value }
  }

  function mainPreviewRun() {
    const runId = autoLocateRunId.value
    const source = currentShareSource()
    const current = () => props.open && runId === autoLocateRunId.value && matchesMainShare(source)
    return { source, current, identify: canAutoIdentify(), mediaType: state.tmdb_media_type }
  }

  function clearIdentifiedSavepath() {
    if (autoIdentifiedSource?.savepath && state.savepath === autoIdentifiedSource.savepath) {
      state.savepath = ''
      savepathTouched.value = false
    }
    savepathLastApplied.value = ''
    appliedSavepathAuto.value = null
    savepathCandidates.value = { transfer: null, library: null }
    savepathFallbackReason.value = ''
  }

  function discardForeignIdentification() {
    const source = autoIdentifiedSource
    if (!source || matchesMainShare(source)) return
    clearIdentifiedSavepath()
    autoIdentifiedSource = null
    if (source.title && state.taskname === source.title) state.taskname = ''
    if (source.title && tmdbQuery.value === source.title) {
      tmdbQuery.value = ''
      tmdbResults.value = []
      showTmdbSearch.value = false
    }
    if (source.tmdb_id && state.tmdb_id === source.tmdb_id) {
      state.tmdb_id = null
      if (state.tmdb_media_type === source.media_type) state.tmdb_media_type = 'tv'
      runweekRequest++
      if (state.runweek_mode === 'auto') {
        state.runweek_mode = 'manual'
        state.runweek = []
      }
    }
  }

  const ZERO_VIDEO_SHARE_MSG = '该分享链接内未检测到任何视频文件，已拦截避免创建空追剧任务'

  function isConfirmedZeroVideoPreview(item?: SharePreviewBatchItem): boolean {
    if (!item?.ok || item.preview_complete !== true) return false
    if (
      item.preview_state === 'content_defect' &&
      (item.failure_kind === 'no_main_video' || (item.video_count ?? 0) === 0)
    ) {
      return true
    }
    return item.preview_state === 'complete' && item.video_count === 0
  }

  function isZeroVideoReason(message?: string | null): boolean {
    return String(message || '').includes('未检测到任何视频文件')
  }

  function usablePreview(item?: SharePreviewBatchItem): item is SharePreviewBatchItem {
    return !!item?.ok && item.preview_complete === true && item.preview_state === 'complete'
      && (item.video_count ?? 0) > 0
  }

  function autoDrillSubdirFid(row: SharePreviewBatchItem) {
    const fid = String(row.pdir_fid || row.resolved_pdir_fid || '').trim()
    // 排除根目录与路径型 fid（如百度的 '/'）。
    return fid !== '0' && fid !== 'root' && !fid.includes('/') ? fid : ''
  }

  function fillShareTitle(title: string | null | undefined, priority: AutoTitlePriority) {
    if (!title) return
    const previous = autoIdentifiedSource
    const upgrade = priority === 'identified' && previous?.title === state.taskname
      && (previous.autoTitlePriority === 'preview' || previous.autoTitlePriority === 'resource')
    if (state.taskname.trim() && !upgrade) return
    state.taskname = title
    if (!isEditing.value && mainShare.value) {
      autoIdentifiedSource ??= currentShareSource()
      autoIdentifiedSource.title = title
      autoIdentifiedSource.autoTitlePriority = priority
    }
  }

  function applyMainIdentification(run: ReturnType<typeof mainPreviewRun>, item?: SharePreviewBatchItem) {
    if (!run.current() || !run.identify || !canAutoIdentify() || !usablePreview(item)) return
    const title = item.identified_title?.trim()
    const id = item.identified_tmdb_id
    if (!title || !id || id <= 0 || run.mediaType !== state.tmdb_media_type) return
    autoIdentifiedSource ??= run.source
    autoIdentifiedSource.tmdb_id = id
    state.tmdb_id = id
    if (item.identified_media_type === 'movie' || item.identified_media_type === 'tv') {
      state.tmdb_media_type = item.identified_media_type
      autoIdentifiedSource.media_type = item.identified_media_type
    }
    fillShareTitle(title, 'identified')
    if (state.tmdb_media_type === 'tv') void applyAutoRunweekFromTmdb(id, state.tmdb_media_type)
    triggerAutoFillSavepath(false)
    return autoIdentifiedSource
  }

  /** 验证全部链接：编辑态走后端接口落库，新建态仅前端展示 */
  async function checkAllShareLinks() {
    const main = extractShareUrlFromPastedText(state.shareurl)
    if (!main) {
      toast.error('请先填写主分享链接')
      return
    }
    invalidateMainPreview()
    const run = mainPreviewRun()
    backupChecking.value = true
    try {
      const urls = [main, ...backupLinks.value.map((x) => x.url).filter(Boolean)]
      const applyResults = (rows: { url: string; ok: boolean; message?: string | null }[]) => {
        if (!run.current()) return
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
      let hasZeroVideo = false
      if (isEditing.value && props.editTask?.id) {
        // 传入表单当前列表：尚未保存的备用链接也能拿到验证结果（已保存的同时落库）
        const res = await checkShareUrlsMutation.mutateAsync({ taskId: props.editTask.id, shareurls: urls })
        const mapped = (res.items || []).map((x) => {
          const zeroVideo = !x.ok && isZeroVideoReason(x.message)
          if (zeroVideo) hasZeroVideo = true
          return {
            url: x.url,
            ok: x.ok,
            message: zeroVideo ? (x.message || ZERO_VIDEO_SHARE_MSG) : x.message,
          }
        })
        applyResults(mapped)
      } else {
        const { identify, source: { account_name } } = run
        const batches = [previewShareBatch({ shareurls: identify ? [main] : urls, account_name, identify })]
        if (identify && urls.length > 1) batches.push(previewShareBatch({ shareurls: urls.slice(1), account_name }))
        const rows = (await Promise.all(batches)).flatMap(res => res.items || [])
        const mainBatchRow = rows.find(x => x.shareurl.trim() === main) || null
        if (run.current()) {
          mainBatchPreview.value = (Boolean(pinnedMainUrl) || hasShareDirectory(main)) ? null : mainBatchRow
        }
        applyMainIdentification(run, mainBatchRow ?? undefined)
        const mapped = rows.map((x) => {
          const zeroVideo = isConfirmedZeroVideoPreview(x)
          if (zeroVideo) hasZeroVideo = true
          return {
            url: String(x.shareurl || '').trim(),
            ok: Boolean(x.ok) && !zeroVideo,
            message: zeroVideo ? (x.message || ZERO_VIDEO_SHARE_MSG) : x.message,
          }
        })
        applyResults(mapped)
      }
      if (run.current()) {
        if (hasZeroVideo) toast.error(ZERO_VIDEO_SHARE_MSG)
        else toast.success('链接验证完成')
      }
    } catch (e: any) {
      if (run.current()) toast.error(e?.message || '链接验证失败')
    } finally {
      if (run.current()) backupChecking.value = false
    }
  }

  async function applyAutoRunweekFromTmdb(tmdbId: number, mediaType: 'tv' | 'movie') {
    const request = ++runweekRequest
    if (mediaType !== 'tv' || tmdbId <= 0) {
      state.runweek_mode = 'manual'
      state.runweek = []
      return
    }
    state.runweek_mode = 'auto'
    const detail = await fetchTMDBDetail('tv', tmdbId).catch(() => null)
    if (request !== runweekRequest || state.tmdb_id !== tmdbId || state.tmdb_media_type !== 'tv' || state.runweek_mode !== 'auto') return
    state.runweek = extractRunweekFromTmdbDetail(detail)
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

  function selectedDirectoryUrl(base: string, dir: { root: boolean; pdir_fid?: string }) {
    if (dir.root) return stripShareurlSubdir(base)
    return dir.pdir_fid ? getShareurl(base, { fid: dir.pdir_fid }) : base
  }

  function onMainPasscodeApplied(passcode: string) {
    const current = String(state.shareurl || '').trim()
    if (!current || !passcode) return
    const merged = mergeShareurlPasscode(current, passcode)
    if (merged !== current) {
      setMainUrl(merged)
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

  function driveMismatch(url: string, account = state.account_choice) {
    if (!account || account === '__AUTO__') return null
    const linkDrive = detectDriveTypeByUrl(extractShareUrlFromPastedText(url))
    const chosen = accountDriveType(account).toLowerCase()
    if (!linkDrive || !chosen || chosen === linkDrive || !Object.hasOwn(DRIVE_TYPE_LABELS, chosen)) return null
    const label = (code: string) => {
      const name = DRIVE_TYPE_LABELS[code]
      return name.endsWith('盘') ? name : name + '网盘'
    }
    return {
      message: `当前分享链接属于${label(linkDrive)}，与所选账号（${label(chosen)}）不一致`,
      account: activeAccounts.value.find(a => String(a.drive_type || '').trim().toLowerCase() === linkDrive)?.name,
    }
  }

  const shareUrls = computed(() => sourceMode.value === 'auto' ? [] : [state.shareurl, ...backupLinks.value.map(row => row.url)]
    .map(extractShareUrlFromPastedText).filter(Boolean))
  const effectiveMain = computed(() => shareUrls.value[0] || '')
  const shareMismatch = computed(() => driveMismatch(effectiveMain.value))

  function switchShareAccount() {
    const account = shareMismatch.value?.account
    if (!account) return
    state.account_choice = account
    state.startfid = ''
    toast.info('已切换网盘账号，请确认保存路径是否合适')
  }

  function checkShareDrive(url = effectiveMain.value) {
    const mismatch = driveMismatch(url)
    if (!mismatch) return true
    toast.error(mismatch.message + '，请先切换账号或更换链接')
    return false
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

  function currentDriveType() {
    if (state.account_choice !== '__AUTO__') {
      const acc = (accountsData.value || []).find(a => String(a.name) === state.account_choice)
      if (acc) return String(acc.drive_type || '').trim() || null
    }
    const dt = detectDriveTypeByUrl(effectiveMain.value)
    if (dt) return String(dt)
    if (state.preferred_accounts.length > 0) {
      for (const pname of state.preferred_accounts) {
        const pref = (accountsData.value || []).find(a => String(a.name) === pname && a.enabled !== false)
        if (pref) return String(pref.drive_type || '').trim() || null
      }
      const prefAny = (accountsData.value || []).find(a => String(a.name) === state.preferred_accounts[0])
      if (prefAny) return String(prefAny.drive_type || '').trim() || null
    }
    return null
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

  function applySavepathCandidate(mode: SavepathRecommendMode, showToast = false) {
    const picked = mode === 'transfer' ? savepathCandidates.value.transfer : savepathCandidates.value.library
    if (!picked?.path) return
    manualSavepathMode.value = mode
    savepathModePref.value = mode
    savepathFallbackReason.value = ''
    try {
      localStorage.setItem(SAVEPATH_PREF_STORAGE_KEY, mode)
    } catch {
      // ignore storage quota errors
    }
    void patchUiPrefs({ drama_savepath_mode: mode })
    state.savepath = picked.path
    if (autoIdentifiedSource) autoIdentifiedSource.savepath = picked.path
    savepathLastApplied.value = picked.path
    savepathTouched.value = false
    appliedSavepathAuto.value = buildSavepathAutoMeta(picked, false, mode)
    if (showToast) {
      toast.success(`已切换为${mode === 'transfer' ? '落转存目录' : '直达媒体库（首选）'}：${picked.path}`)
    }
  }

  async function loadAppendFolderTmdbId(): Promise<boolean> {
    try {
      const cfg = await fetchTMDBConfig()
      return cfg?.append_folder_tmdb_id === true
    } catch {
      return false
    }
  }

  async function autoFillSavepath(runId: number, opts: { force?: boolean } = {}) {
    const force = Boolean(opts.force)
    const { tmdb_id, tmdb_media_type } = state
    const dt = currentDriveType()
    if (!dt && !state.tmdb_id && !state.taskname.trim()) {
      if (force) {
        toast.info('请先填写任务名称或选择 TMDB 影视信息后再推荐路径')
      }
      return
    }

    if (force) recommendingSavepath.value = true
    try {
      const [detail, rules, monitorCtx, appendFolderTmdbId] = await Promise.all([
        getTmdbDetailForCurrent(),
        loadCategoryRulesCached(),
        loadMonitorContextCached(),
        loadAppendFolderTmdbId(),
      ])
      if (runId !== savepathRecommendRunId.value || tmdb_id !== state.tmdb_id || tmdb_media_type !== state.tmdb_media_type) return

      const hasActiveMonitor = Boolean(
        monitorCtx.sources.some((s) => s.enabled !== false && s.source_type !== 'local')
        || monitorCtx.jobs.some((j) => j.enabled !== false),
      )
      const effective = resolveEffectiveSavepathMode({
        manualChoice: manualSavepathMode.value,
        userPref: loadStoredSavepathModePref(),
        hasActiveMonitorOrganize: hasActiveMonitor,
      })
      savepathModePref.value = effective.mode

      const rec = recommendDramaSavepaths({
        accounts: accountsData.value || [],
        accountChoice: state.account_choice,
        preferredAccounts: state.preferred_accounts,
        driveType: dt,
        mediaType: String(state.tmdb_media_type || '').toLowerCase(),
        taskname: state.taskname,
        tmdbId: state.tmdb_id,
        tmdbDetail: detail,
        appendFolderTmdbId,
        categoryRules: rules,
        monitorSources: monitorCtx.sources,
        organizeTasks: monitorCtx.jobs,
        modePref: effective.mode,
        enforceDirectGate: true,
      })
      if (!rec.nameSeg) {
        if (force) {
          toast.info('请先填写任务名称或匹配 TMDB 影片名称后再推荐路径')
        }
        return
      }

      savepathCandidates.value = {
        transfer: rec.transfer,
        library: rec.library,
      }
      savepathFallbackReason.value = rec.directFallbackReason || ''

      // 编辑已有任务或用户已手改路径时，仅刷新下方双胶囊备选，不强行覆盖输入框（除非用户主动点「推荐路径」）
      if (!force) {
        if (isEditing.value) return
        if (savepathTouched.value) return
        const currentSave = String(state.savepath || '').trim()
        if (currentSave && currentSave !== savepathLastApplied.value) return
      }

      const chosen = rec.chosen
      if (!chosen?.path) {
        if (force) {
          toast.info('未生成可用推荐路径，请先在「网盘账号」中配置默认转存目录或点击右侧「浏览」手动选择')
        }
        return
      }

      const initialSuggestion = !force && !isDirty.value
      state.savepath = chosen.path
      if (autoIdentifiedSource && matchesMainShare(autoIdentifiedSource)) autoIdentifiedSource.savepath = chosen.path
      if (initialSuggestion) initialFormSnapshot.value = buildTaskFormSnapshot()
      savepathLastApplied.value = chosen.path
      savepathTouched.value = false
      appliedSavepathAuto.value = buildSavepathAutoMeta(chosen, false, effective.mode)
      if (force) {
        toast.success(`已推荐保存路径（${chosen.source}）：${chosen.path}`)
      }
    } catch (err) {
      if (force && runId === savepathRecommendRunId.value) {
        toast.error(extractErrorMessage(err, '计算推荐路径失败，请稍后重试'))
      }
    } finally {
      if (runId === savepathRecommendRunId.value) {
        recommendingSavepath.value = false
      }
    }
  }

  function triggerAutoFillSavepath(force = false) {
    savepathRecommendRunId.value += 1
    const runId = savepathRecommendRunId.value
    autoFillSavepath(runId, { force }).catch(() => {})
  }

  // 切换网盘账号、优先网盘队列或账号列表加载完成后，如未手改保存路径则自动重算对应网盘路径
  watch(
    () => [state.account_choice, state.preferred_accounts.join(','), (accountsData.value || []).length] as const,
    () => {
      if (isInitializing.value) return
      if (!state.tmdb_id && !state.taskname.trim()) return
      triggerAutoFillSavepath(false)
    },
  )

  // Auto-preview: watch shareurl changes with debounce
  watch([
    mainShare,
    () => Boolean(shareMismatch.value),
    previewAccount,
    sourceMode,
  ], ([newUrl, mismatch, account, mode], [oldUrl, , oldAccount]) => {
    if (isInitializing.value) return
    if (autoPreviewTimer.value) clearTimeout(autoPreviewTimer.value)
    invalidateMainPreview()
    const sameShare = newUrl === oldUrl && account === oldAccount
    if (!sameShare) {
      state.startfid = ''
      resetStartfidPicker()
      discardForeignIdentification()
      if (mainShare.value !== suppressedAutoIdentifyUrl) suppressedAutoIdentifyUrl = ''
      mainLinkStatus.value = 'unknown'
      mainLinkReason.value = null
    }
    // 仅同一批次已将识别来源更新到目标目录时，保留正在计算的路径。
    if (mismatch || (!sameShare && !autoIdentifiedSource)) savepathRecommendRunId.value += 1
    recommendingSavepath.value = false
    previewError.value = ''
    previewItems.value = []
    previewTotal.value = 0
    if (newUrl !== pinnedMainUrl) pinnedMainUrl = ''
    const directorySelected = Boolean(pinnedMainUrl) || hasShareDirectory(newUrl)
    if (mode !== 'manual' || !newUrl || mismatch) return
    if (directorySelected && !canAutoIdentify()) return

    autoPreviewTimer.value = setTimeout(async () => {
      const run = mainPreviewRun()
      previewHint.value = '正在自动定位...'

      try {
        const url = newUrl.trim()

        // Step 1: Use previewShareBatch to get pdir_fid
        const batchRes = await previewShareBatch({
          shareurls: [url], account_name: run.source.account_name, identify: run.identify,
        })
        if (!run.current()) return

        const row = (batchRes.items || []).find(x => String(x.shareurl || '').trim() === url)
        mainBatchPreview.value = directorySelected ? null : (row || null)
        if (row && isConfirmedZeroVideoPreview(row)) {
          mainLinkStatus.value = 'invalid'
          mainLinkReason.value = row.message || ZERO_VIDEO_SHARE_MSG
          previewHint.value = row.message || ZERO_VIDEO_SHARE_MSG
          return
        }
        const identified = applyMainIdentification(run, row)
        if (directorySelected) {
          previewHint.value = ''
          return
        }
        const usable = usablePreview(row)
        const fid = usable ? autoDrillSubdirFid(row) : ''
        if (fid) {
          const resolved = getShareurl(url, { fid })
          if (resolved !== url) {
            // 同步 watcher 执行前，只迁移本行刚写入的识别结果，不能沿用先前校验的结果。
            if (identified) autoIdentifiedSource = { ...identified, shareurl: resolved }
            state.shareurl = resolved
            previewHint.value = '已自动定位到实际文件夹'
            return
          }
        }

        // Step 2: Preview share to get file list
        const res = await previewShare(buildPreviewParams({ shareurl: url }))
        if (!run.current()) return

        if (res?.items?.length) {
          previewItems.value = res.items
          previewTotal.value = res.items.length

          // If there's only one directory, try auto-drilling
          const dirs = res.items.filter((i: any) => i.is_dir)
          if (usable && dirs.length === 1 && res.items.length === 1) {
            const deepRes = await previewShare(buildPreviewParams({ shareurl: url, pdir_fid: dirs[0].fid }))
            if (!run.current()) return
            if (deepRes?.items?.length && (deepRes.pdir_fid ?? dirs[0].fid) === dirs[0].fid) {
              previewItems.value = deepRes.items
              previewTotal.value = deepRes.items.length
              // Rewrite shareurl to deep path
              const deepUrl = getShareurl(url, { fid: dirs[0].fid })
              if (deepUrl !== url) {
                state.shareurl = deepUrl
                previewHint.value = `已自动进入: ${dirs[0].name}`
                return
              }
            }
          }

          // Step 3: Auto-fill task name
          if (usable && !state.taskname && !state.tmdb_id) {
            // Use first item name or share name from response
            const firstDir = res.items.find((i: any) => i.is_dir)
            fillShareTitle(firstDir?.name || res.items[0]?.name, 'preview')
          }

          previewHint.value = `已预览 ${previewTotal.value} 个文件`
        } else {
          previewHint.value = '链接无效或无文件'
        }

        // Step 4: Auto-fill savepath
        if (run.current() && usable && (!run.identify || !state.tmdb_id)) triggerAutoFillSavepath(false)
      } catch (e: any) {
        if (!run.current()) return
        previewHint.value = '预览失败: ' + (e?.message || '网络错误')
      }
    }, 800)
  }, { flush: 'sync' })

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
      ...state.episodeOrder,
      custom_naming_template_id: state.custom_naming_template_id.trim() || undefined,
      allow_archives: Boolean(state.auto_unarchive_enable),
      ...overrides,
    }
  }

  async function handlePreview() {
    const url = state.shareurl.trim()
    if (!url || !checkShareDrive(url)) return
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
    fillShareTitle(items[0]?.name, 'preview')
    previewHint.value = items.length ? `已预览 ${items.length} 个文件` : '链接无效或无文件'
  }

  /** 预览弹窗“使用当前文件夹”：根目录则剥除子目录定位，否则将 fid 写回 shareurl */
  function onPickShareFolder(payload: { shareurl?: string; root: boolean; pdir_fid?: string; name?: string }) {
    const target = selectedDirectoryUrl(payload.shareurl || mainShare.value, payload)
    if (!target) return
    setMainUrl(target)
    state.startfid = ''
    const label = payload.root ? '分享根目录' : payload.name || '当前文件夹'
    previewHint.value = '已使用' + label
    toast.success('已选择' + label)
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
    savepathTouched.value = true
    appliedSavepathAuto.value = null
    showPathBrowser.value = false
  }

  function useCurrentPath(withTaskname: boolean) {
    const base = browsePath.value || '/'
    if (withTaskname && state.taskname?.trim()) {
      state.savepath = `${base}/${state.taskname.trim()}`.replace(/\/+/g, '/')
    } else {
      state.savepath = base
    }
    savepathTouched.value = true
    appliedSavepathAuto.value = null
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
      if (q !== tmdbQuery.value.trim()) return
      tmdbSearchConfigured.value = Boolean(data.configured)
      tmdbResults.value = data.items || []
    } catch (e: any) {
      toast.error(e?.message || 'TMDB搜索失败')
    } finally {
      tmdbSearching.value = false
    }
  }

  async function selectTmdb(item: TMDBBrief) {
    if (autoIdentifiedSource && (item.id !== autoIdentifiedSource.tmdb_id || item.media_type !== autoIdentifiedSource.media_type)) {
      if (state.taskname === autoIdentifiedSource.title) state.taskname = ''
      clearIdentifiedSavepath()
    }
    autoIdentifiedSource = null
    savepathRecommendRunId.value++
    recommendingSavepath.value = false
    state.tmdb_id = item.id || null
    state.tmdb_media_type = (item.media_type as 'tv' | 'movie') || state.tmdb_media_type
    if (!state.taskname) {
      state.taskname = item.title || item.name || ''
    }
    await applyAutoRunweekFromTmdb(Number(item.id) || 0, state.tmdb_media_type)
    if (state.tmdb_id !== item.id) return
    showTmdbSearch.value = false
    toast.success(`已关联: ${item.title || item.name} (${item.id})`)
    // 绑定 TMDB 后立即根据选择的网盘/链接和分类规则自动填充保存路径
    triggerAutoFillSavepath(false)
  }

  function clearTmdbSelection() {
    invalidateMainPreview()
    suppressedAutoIdentifyUrl = mainShare.value
    savepathRecommendRunId.value++
    recommendingSavepath.value = false
    runweekRequest++
    if (autoIdentifiedSource) {
      clearIdentifiedSavepath()
      if (state.tmdb_media_type === autoIdentifiedSource.media_type) state.tmdb_media_type = 'tv'
      const { title, autoTitlePriority } = autoIdentifiedSource
      autoIdentifiedSource = { ...currentShareSource(), title, autoTitlePriority }
    }
    state.tmdb_id = null
    state.runweek_mode = 'manual'
    state.runweek = []
    tmdbQuery.value = ''
    tmdbResults.value = []
    showTmdbSearch.value = false
    toast.success('已清除 TMDB 关联')
  }

  // ===== StartFID Picker =====
  function resetStartfidPicker() {
    startfidRequest++
    showStartfidPicker.value = false
    startfidLoading.value = false
    startfidItems.value = []
    startfidError.value = ''
  }

  async function openStartfidPicker() {
    if (!state.shareurl.trim()) {
      toast.error('请先填写分享链接')
      return
    }
    const request = ++startfidRequest
    showStartfidPicker.value = true
    startfidLoading.value = true
    startfidError.value = ''
    startfidItems.value = []
    try {
      const data = await previewShare(buildPreviewParams({ max_items: 500, startfid: null }))
      if (request !== startfidRequest) return
      // Filter non-dir files and sort by date descending (newest first)
      const files = (data.items || []).filter((item) => !item.is_dir)
      files.sort((a, b) => {
        const ta = parseServerDate(a.updated_at)?.getTime() ?? 0
        const tb = parseServerDate(b.updated_at)?.getTime() ?? 0
        return tb - ta
      })
      startfidItems.value = files
    } catch (e: any) {
      if (request === startfidRequest) startfidError.value = e?.message || '获取文件列表失败'
    } finally {
      if (request === startfidRequest) startfidLoading.value = false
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
    const shareurlTrim = effectiveMain.value
    const isManualWithLink = sourceMode.value === 'manual' && Boolean(shareurlTrim)
    const effectiveTrigger =
      isManualWithLink && (!isEditing.value || state.auto_search_trigger === 'on_missing')
        ? 'on_missing'
        : state.auto_search_trigger
    const effectiveAutoSearch = isManualWithLink
      ? Boolean(state.auto_search_enabled)
      : Boolean(state.auto_search_enabled) || Boolean(state.dynamic_search_each_run) || !shareurlTrim
    const effectiveAutoUpdate115 = isManualWithLink
      ? (effectiveTrigger !== 'on_missing' && Boolean(state.auto_update_115_shareurl) && effectiveAutoSearch)
      : Boolean(effectiveAutoSearch)
    // 强制红线：编辑保存 extra 时完整保留后端存量 quality_state / manual_full_upgrade / ended / auto_search 运行态等未触碰键
    const preservedExtra: Record<string, any> =
      isEditing.value && props.editTask?.extra && typeof props.editTask.extra === 'object'
        ? JSON.parse(JSON.stringify(props.editTask.extra))
        : {}
    if (sourceMode.value === 'auto') delete preservedExtra.selected_fids
    const preservedAutoSearch = preservedExtra.auto_search && typeof preservedExtra.auto_search === 'object'
        ? { ...preservedExtra.auto_search }
        : {}
    const preservedQualityPolicy =
      preservedExtra.quality_policy && typeof preservedExtra.quality_policy === 'object'
        ? { ...preservedExtra.quality_policy }
        : {}

    const extra: Record<string, any> = {
      ...preservedExtra,
      runweek_mode: state.runweek_mode,
      runweek: state.runweek_mode === 'auto' ? [] : [...state.runweek],
      update_subdir_resave_mode: state.update_subdir_resave_mode,
      auto_update_115_shareurl: effectiveAutoUpdate115,
      dynamic_search_each_run: sourceMode.value === 'auto',
      magnet_fallback_enabled: Boolean(state.magnet_fallback_enabled),
      dedup_library_episodes: Boolean(state.dedup_library_episodes),
      allow_multi_version_coexist: Boolean(state.allow_multi_version_coexist),
      auto_season_subdir: Boolean(state.auto_season_subdir),
      auto_delete_on_complete: Boolean(state.auto_delete_on_complete),
      ai_fallback_enabled: Boolean(state.ai_fallback_enabled),
      auto_unzip: Boolean(state.auto_unarchive_enable),
      auto_unzip_clean: Boolean(state.auto_unarchive_clean),
      auto_unzip_clean_dir: Boolean(state.auto_unarchive_clean_zipdir),
      auto_search: {
        ...preservedAutoSearch,
        enabled: effectiveAutoSearch,
        keep_manual: sourceMode.value === 'manual',
        trigger: effectiveTrigger,
        min_interval_minutes: Number(state.auto_search_min_interval_minutes),
      },
    }

    if (state.preferred_accounts.length) {
      extra.preferred_accounts = [...state.preferred_accounts]
    } else {
      delete extra.preferred_accounts
    }
    const mvLabel = String(state.multi_version_label || '').trim()
    if (state.allow_multi_version_coexist && mvLabel) {
      extra.multi_version_label = mvLabel
    } else {
      delete extra.multi_version_label
    }
    const seasonTpl = String(state.season_folder_template || '').trim()
    if (state.auto_season_subdir && seasonTpl) {
      extra.season_folder_template = seasonTpl
    } else {
      delete extra.season_folder_template
    }
    // v2.61.2 (INV-08): 写入 savepath_auto 元数据供后端跨盘切源时安全重锚（用户手改路径时显式标记 user_customized=true）
    const normCurrentSavepath = normalizeSavepath(state.savepath)
    const activeAutoMeta = appliedSavepathAuto.value
    const preservedAutoMeta =
      preservedExtra.savepath_auto && typeof preservedExtra.savepath_auto === 'object'
        ? { ...preservedExtra.savepath_auto }
        : null
    if (
      activeAutoMeta
      && !savepathTouched.value
      && normCurrentSavepath
      && normCurrentSavepath === normalizeSavepath(activeAutoMeta.applied_path)
    ) {
      extra.savepath_auto = { ...activeAutoMeta, user_customized: false }
    } else if (preservedAutoMeta) {
      const unchangedFromPreserved =
        preservedAutoMeta.user_customized !== true
        && normCurrentSavepath
        && normCurrentSavepath === normalizeSavepath(String(preservedAutoMeta.applied_path || ''))
      extra.savepath_auto = unchangedFromPreserved
        ? preservedAutoMeta
        : { ...preservedAutoMeta, applied_path: normCurrentSavepath, user_customized: true }
    } else if (normCurrentSavepath) {
      extra.savepath_auto = {
        mode: savepathModePref.value,
        drive_type: currentDriveType(),
        managed_root: '',
        relative_subpath: '',
        applied_path: normCurrentSavepath,
        user_customized: true,
      }
    }
    if (state.variety_episode_mode) {
      extra.variety_episode_mode = state.variety_episode_mode
    } else {
      delete extra.variety_episode_mode
    }
    if (state.variety_extra_policy) {
      extra.variety_extra_policy = state.variety_extra_policy
    } else {
      delete extra.variety_extra_policy
    }
    const parsedExcludeKws = parseExcludeKeywordsText(state.exclude_keywords_text)
    if (parsedExcludeKws.length) {
      extra.exclude_keywords = parsedExcludeKws
    } else {
      delete extra.exclude_keywords
    }
    if (state.tmdb_season_skip_unmatched) {
      extra.tmdb_season_skip_unmatched = true
    } else {
      delete extra.tmdb_season_skip_unmatched
    }
    if (state.custom_naming_template_id.trim()) {
      extra.custom_naming_template_id = state.custom_naming_template_id.trim()
    } else {
      delete extra.custom_naming_template_id
    }
    if (state.only_after_episode && Number(state.only_after_episode) > 0) {
      extra.only_after_episode = Number(state.only_after_episode)
    } else {
      delete extra.only_after_episode
    }
    if (state.only_after_season && Number(state.only_after_season) > 0) {
      extra.only_after_season = Number(state.only_after_season)
    } else {
      delete extra.only_after_season
    }

    if (state.quality_override === 'inherit') {
      if ('quality_policy' in extra) {
        extra.quality_policy = { override: 'inherit' }
      }
    } else if (state.quality_override === 'disabled') {
      extra.quality_policy = { override: 'disabled' }
    } else {
      const waitHours = Number.isFinite(Number(state.quality_wait_max_hours))
        ? Math.max(0, Math.min(72, Math.round(Number(state.quality_wait_max_hours))))
        : 10
      const maxGb = Number.isFinite(Number(state.quality_max_file_size_gb))
        ? Math.max(0, Math.min(500, Math.round(Number(state.quality_max_file_size_gb) * 1000) / 1000))
        : 0
      extra.quality_policy = {
        ...preservedQualityPolicy,
        override: 'custom',
        mode: state.quality_mode,
        target_quality: state.quality_target,
        cutoff_quality: state.quality_cutoff,
        wait_max_hours: waitHours,
        wait_cutoff_time: String(state.quality_wait_cutoff_time || '').trim(),
        hdr_preference: state.quality_hdr_preference,
        block_cam_ts: Boolean(state.quality_block_cam_ts),
        max_file_size_gb: maxGb,
      }
    }
    return {
      task_type: 'drama',
      taskname: state.taskname.trim() || '未命名任务',
      shareurl: shareurlTrim,
      shareurls: [...shareUrls.value],
      savepath: state.savepath.trim(),
      sync_task_uids: syncTasksLoaded.value
        ? state.sync_task_uids.filter((uid) => validSyncTaskUidSet.value.has(uid))
        : [...state.sync_task_uids],
      pattern: state.pattern.trim() || null,
      replace: state.replace.trim() || null,
      enddate: state.enddate.trim() || null,
      ignore_extension: state.ignore_extension,
      sort_index: state.sort_index,
      ...(sourceMode.value === 'auto' ? { startfid: null } : !isEditing.value || state.startfid.trim() !== (props.editTask?.startfid || '') ? { startfid: state.startfid.trim() || null } : {}),
      account_name: accountName,
      update_subdir: state.update_subdir.trim() || null,
      tmdb_id: state.tmdb_id,
      tmdb_media_type: state.tmdb_id ? state.tmdb_media_type : null,
      ...state.episodeOrder,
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
    normalizeMainShareurlInput()
    discardForeignIdentification()
    if (!checkShareDrive()) return
    const hasUrl = Boolean(effectiveMain.value)
    if (sourceMode.value === 'manual' && !hasUrl) {
      toast.error('自定义链接模式下请至少填写 1 条分享链接，或切回「全自动托管」')
      return
    }
    if (!hasUrl && !state.taskname.trim() && !state.tmdb_id) {
      toast.error('未填写分享链接时，请至少填写任务名称或关联 TMDB')
      return
    }
    if (!state.savepath.trim()) {
      toast.error('请填写保存路径')
      return
    }
    if (hasUrl && mainLinkStatus.value === 'invalid' && isZeroVideoReason(mainLinkReason.value)) {
      toast.error(ZERO_VIDEO_SHARE_MSG)
      return
    }
    if (state.quality_override === 'custom') {
      const ct = String(state.quality_wait_cutoff_time || '').trim()
      if (ct && !/^([01]\d|2[0-3]):([0-5]\d)$/.test(ct)) {
        toast.error('画质策略黄金兜底时刻格式无效，请填写 HH:MM（如 19:30）或留空')
        qualityPolicyOpen.value = true
        return
      }
    }
    if (!hasUrl) state.auto_search_enabled = true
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
        toast.success(!payload.enabled ? '已保存，追剧已暂停' : hasUrl
          ? '已添加追剧，将自动开始首次转存'
          : '已添加追剧，找到可用链接后将自动转存')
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
    if (!checkShareDrive()) return
    if (!effectiveMain.value && !state.taskname.trim()) {
      toast.error('请填写分享链接或任务名称')
      return
    }
    if (!state.savepath.trim()) {
      toast.error('请填写保存路径')
      return
    }
    if (Boolean(effectiveMain.value) && mainLinkStatus.value === 'invalid' && isZeroVideoReason(mainLinkReason.value)) {
      toast.error(ZERO_VIDEO_SHARE_MSG)
      return
    }
    if (state.quality_override === 'custom') {
      const ct = String(state.quality_wait_cutoff_time || '').trim()
      if (ct && !/^([01]\d|2[0-3]):([0-5]\d)$/.test(ct)) {
        toast.error('画质策略黄金兜底时刻格式无效，请填写 HH:MM（如 19:30）或留空')
        qualityPolicyOpen.value = true
        return
      }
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
    if (!checkShareDrive(rawBaseUrl)) return
    const baseUrl = sel.passcode ? mergeShareurlPasscode(rawBaseUrl, sel.passcode) : rawBaseUrl
    if (!baseUrl) {
      toast.error('缺少有效的分享链接')
      return
    }
    const targetShareurl = selectedDirectoryUrl(baseUrl, sel)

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

  function buildTaskFormSnapshot(): string {
    // 提交时会合并或省略部分字段。直接比较输入值，忽略自动更新日和链接检测结果。
    return JSON.stringify({
      ...state,
      runweek: state.runweek_mode === 'auto' ? [] : [...state.runweek].sort(),
      sourceMode: sourceMode.value,
      namingChoice: hasCustomNamingOverride.value ? undefined : unifiedNamingChoice.value,
      preferredAccountPicker: preferredAccountPicker.value,
      backupInput: backupInput.value,
      backupLinks: backupLinks.value.map(link => link.url),
    })
  }

  const isDirty = computed(() => {
    if (!props.open || !initialFormSnapshot.value) return false
    return buildTaskFormSnapshot() !== initialFormSnapshot.value
  })

  async function requestClose() {
    if (submitting.value) return
    if (isDirty.value) {
      const ok = await confirmDialog({
        title: '放弃未保存的改动？',
        description: isEditing.value
          ? '当前追剧任务有尚未保存的修改，直接关闭将丢失本次编辑内容。'
          : '当前新建表单已填写内容尚未保存，直接关闭将丢失已填写内容。',
        confirmText: '放弃并关闭',
        cancelText: '继续编辑',
        variant: 'destructive',
      })
      if (!ok) return
    }
    resetAndClose()
  }

  function handleOverlayClick() {
    // 子弹窗开启中或刚关闭的 350ms 保护期内，禁止点击遮罩穿透关闭主表单，避免丢失未保存内容
    if (showResourceSearch.value || backupPreviewVisible.value || showPathBrowser.value || showTmdbSearch.value || showPreviewModal.value) {
      return
    }
    if (Date.now() - lastSubModalClosedAt.value < 350) {
      return
    }
    void requestClose()
  }

  function resetAndClose() {
    initialFormSnapshot.value = ''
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
      const status = String(a.runtime_status || '').trim()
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
    const url = extractShareUrlFromPastedText(item.shareurl)
    setMainUrl(url, !!item.directorySelected)
    switchSourceMode('manual')
    fillShareTitle(item.taskname, 'resource')
  }

  /** 多选搜索动作：替换主链接 / 追加备用 / 替换指定备用链接 */
  function onResourceAction(key: string, items: TaskSuggestionItem[]) {
    const urls = items.map((x) => extractShareUrlFromPastedText(String(x.shareurl || ''))).filter(Boolean)
    if (!urls.length) return
    const selected = new Set(items.filter(item => item.directorySelected)
      .map(item => extractShareUrlFromPastedText(item.shareurl)))
    switchSourceMode('manual')
    if (key === 'replace_main') {
      const first = items[0]
      const url = urls[0]
      // 旧主链接降为备用，避免直接丢弃已配置链接
      const oldMain = String(state.shareurl || '').trim()
      setMainUrl(url, selected.has(url))
      // 换主链接后原链接内的起始文件已失效
      state.startfid = ''
      mainLinkStatus.value = 'unknown'
      mainLinkReason.value = null
      if (oldMain && oldMain !== url) {
        const kept = backupLinks.value.filter((x) => x.url !== oldMain && x.url !== url)
        // 旧主链接降为备用时也遵守上限，超限则丢弃最后一条
        backupLinks.value = [
          { url: oldMain, status: 'unknown', reason: null, last_checked_at: null },
          ...kept,
        ].slice(0, MAX_BACKUP_LINKS)
      } else {
        backupLinks.value = backupLinks.value.filter((x) => x.url !== url)
      }
      fillShareTitle(first?.taskname, 'resource')
      toast.success('已替换主链接')
      return
    }
    if (key === 'append_backup') {
      if (!state.shareurl.trim()) {
        // 无主链接时首条作为主链接，其余作备用
        setMainUrl(urls[0], selected.has(urls[0]))
        mainLinkStatus.value = 'unknown'
        mainLinkReason.value = null
        appendBackupLinks(urls.slice(1), selected)
        return
      }
      appendBackupLinks(urls, selected)
      return
    }
    if (key === 'replace_one') {
      const origin = resourceSearchOrigin.value
      const index = origin.startsWith('replace:') ? Number(origin.split(':')[1]) : -1
      const url = urls[0]
      if (index < 0 || index >= backupLinks.value.length) return
      const used = usedLinkSet()
      used.delete(backupLinks.value[index].url)
      if (used.has(url)) {
        toast.error('该链接已存在')
        return
      }
      backupLinks.value[index] = { url, status: 'unknown', reason: null, last_checked_at: null }
      if (!selected.has(url) && !hasShareDirectory(url)) locateBackupLink(backupLinks.value[index]).catch(() => {})
      toast.success('已替换备用链接')
    }
  }

  /** 备用区“搜索添加”/行“换链”入口 */
  function openResourceSearchForBackup(origin: 'backup' | `replace:${number}`) {
    resourceSearchOrigin.value = origin
    resourceSearchQuery.value = String(state.taskname || '').trim()
    showResourceSearch.value = true
  }

  return {
    props,
    plugins,
    activeAccounts,
    shareMismatch,
    switchShareAccount,
    syncTasks,
    syncTasksLoaded,
    isSyncTaskMissing,
    removeSyncTask,
    clearSyncTasks,
    isEditing,
    title,
    state,
    previewing,
    previewError,
    previewItems,
    previewTotal,
    showPreviewModal,
    showPathBrowser,
    browsePath,
    browseItems,
    browseLoading,
    browseError,
    showTmdbSearch,
    tmdbQuery,
    tmdbSearching,
    tmdbResults,
    tmdbSearchConfigured,
    showStartfidPicker,
    startfidItems,
    startfidLoading,
    startfidError,
    advancedOpen,
    qualityPolicyOpen,
    fixedShareLinkOpen,
    sourceMode,
    switchSourceMode,
    normalizeMainShareurlInput,
    hasEnabled115Account,
    effectiveDriveOrderPills,
    qualitySummaryPillText,
    openQualityPolicyPanel,
    clearLegacyShareLinks,
    submitting,
    previewHint,
    mainBatchPreview,
    preferredAccountPicker,
    showResourceSearch,
    resourceSearchOpening,
    resourceSearchQuery,
    backupLinks,
    MAX_BACKUP_LINKS,
    backupOpen,
    backupInput,
    backupChecking,
    backupEditSnapshot,
    promotingIndex,
    mainLinkStatus,
    mainLinkReason,
    backupPreviewVisible,
    backupPreviewUrl,
    resourceSearchActions,
    expandedPlugins,
    togglePluginExpand,
    isPluginEnabled,
    togglePluginEnabled,
    activeVarietyDesc,
    hasCustomNamingOverride,
    unifiedNamingChoice,
    unifiedNamingOptions,
    selectedUnifiedNamingInfo,
    handleUnifiedNamingChange,
    weekdays,
    formatSize,
    formatTime,
    savepathCandidates,
    savepathFallbackReason,
    locateBackupLink,
    onBackupUrlEdited,
    addBackupFromInput,
    removeBackupLink,
    moveBackupLink,
    promoteBackupLink,
    openBackupPreview,
    onPickBackupFolder,
    sharePreviewContext,
    statusLabel,
    statusClass,
    checkAllShareLinks,
    onMainPasscodeApplied,
    onBackupPasscodeApplied,
    availablePreferredAccounts,
    accountDriveType,
    addPreferredAccount,
    movePreferredAccount,
    removePreferredAccount,
    normalizeSavepath,
    currentDriveType,
    applySavepathCandidate,
    triggerAutoFillSavepath,
    recommendingSavepath,
    handlePreview,
    onMainPreviewLoaded,
    onPickShareFolder,
    openPathBrowser,
    enterDir,
    browseUp,
    confirmPath,
    useCurrentPath,
    openTmdbSearch,
    doTmdbSearch,
    selectTmdb,
    clearTmdbSelection,
    openStartfidPicker,
    selectStartfid,
    toggleWeekday,
    syncDragIndex,
    moveSyncTask,
    onSyncDragStart,
    onSyncDragOver,
    onSyncDrop,
    onSyncDragEnd,
    handleSubmit,
    handleRunOnce,
    onPreviewTransferSelected,
    onPreviewSetOnlyAfter,
    handleOverlayClick,
    requestClose,
    isDirty,
    resetAndClose,
    resourceSearchDriveType,
    resourceSearchDriveTypes,
    openResourceSearch,
    onResourceSelected,
    onResourceAction,
    openResourceSearchForBackup,
    getTmdbTitle,
    getTmdbYear,
    getTmdbPoster,
    globalEpisodeMode,
    effectiveVarietyEpisodeMode,
  }
}

export type CreateTaskFormContext = ReturnType<typeof useCreateTaskForm>

export const CREATE_TASK_FORM_KEY: InjectionKey<CreateTaskFormContext> = Symbol('CreateTaskFormContext')

export function useCreateTaskFormContext(): CreateTaskFormContext {
  const ctx = inject(CREATE_TASK_FORM_KEY)
  if (!ctx) {
    throw new Error('useCreateTaskFormContext must be used inside CreateTaskSheet')
  }
  return ctx
}
