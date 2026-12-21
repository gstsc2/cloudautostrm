/**
 * 监控整理（云盘目录监控 → 识别 → 分类 → 重命名 → 入库）的前端类型。
 *
 * 字段以后端为准：
 * - backend/app/schemas/monitor_organize.py
 * - backend/app/api/routes/monitor_organize.py
 * - backend/app/services/monitor_organize/classify.py（分类规则 match 语义）
 */

/** 运行模式：dry_run 只出计划表，apply 才真动网盘 */
export type MonitorOrganizeRunMode = 'dry_run' | 'apply'

/** 冲突策略：skip 跳过 / replace 覆盖 / coexist 共存 / redundant 移入冗余区 / upgrade 智能洗版 */
export type MonitorConflictPolicy = 'skip' | 'replace' | 'coexist' | 'redundant' | 'upgrade'

/** v2.51.0: 可视化自定义洗版规则（零迁移，后端随任务持久化） */
export type MonitorWashRules = {
  resolution_order: string[]
  source_order: string[]
  prefer_tags: string[]
  prefer_keywords: string[]
  exclude_keywords: string[]
  reject_excluded: boolean
  size_preference: 'larger' | 'smaller'
  min_size_mb: number
  max_size_mb: number
}

/** 媒体类型：auto 自动判断 / movie 强制电影 / tv 强制剧集 */
export type MonitorTaskMediaType = 'auto' | 'movie' | 'tv'

/** 动作类型：move 移动+改名 / rename 原地改名（不改目录） */
export type MonitorTaskActionType = 'move' | 'rename'

/**
 * 目录布局：
 * auto 自动（分类/作品/季）/ flat 平铺（作品直接放目标库）/ source 沿用源目录结构 / keep_category 保留源分类一层
 */
export type MonitorDirLayout = 'auto' | 'flat' | 'source' | 'keep_category'

/** 洗版去重策略：off 不处理 / keep_best 只留最优版本 */
export type MonitorDedupePolicy = 'off' | 'keep_best'

/** 执行后动作：生成 STRM / 生成 NFO / 刷新媒体库 / 发送通知 */
export type MonitorPostAction = 'strm' | 'nfo' | 'refresh' | 'notify'

/** 监控源类型：account 网盘账号 / local 本地目录（容器内路径） / offline 离线磁力目录 */
export type MonitorSourceType = 'account' | 'local' | 'offline'

/** v2.48.0: 分网盘自适应监控策略模式 */
export type MonitorMode = 'auto' | 'life_event' | 'local_watch' | 'mtime_prune' | 'fast_listall' | 'recent_poll' | 'full_poll'

export type MonitorModeOptionMeta = {
  value: MonitorMode
  label: string
  suitable: string
  plainHint: string
}

/** v2.48.2 / v3.3.0 WP-6: 全站统一的监控策略大白话说明（含全部 7 枚举兼容回显） */
export const MONITOR_MODE_META: MonitorModeOptionMeta[] = [
  {
    value: 'auto',
    label: '智能增量（推荐）',
    suitable: '全部网盘 & 本地目录',
    plainHint: '自动按当前网盘匹配最快、最省接口的增量监控策略（含站内直推定向快扫与 6 小时防漏对账）。',
  },
  {
    value: 'life_event',
    label: '115 生活事件（仅 115 普通目录）',
    suitable: '仅 115 网盘普通上传/转存目录（需开启「最近操作」）',
    plainHint: '只查 115「最近操作」动态，无变动时 0 次翻目录。注意：115 离线下载不会生成生活事件，含离线的目录请勾选「此目录含 115 离线下载」。',
  },
  {
    value: 'local_watch',
    label: '本地实时监听（仅本地目录）',
    suitable: '仅本地硬盘 / NAS 挂载目录',
    plainHint: '系统实时盯住文件夹，新片刚落盘几秒内立刻触发整理（网络共享盘自动用时间比对兜底）。',
  },
  {
    value: 'mtime_prune',
    label: '目录时间剪枝（适合天翼 / 移动 / 阿里）',
    suitable: '天翼 189 / 移动 139 / 阿里云盘',
    plainHint: '先看文件夹最后修改时间，没变过的旧目录直接跳过不翻，可省 70% 以上请求；阿里配了 OpenAPI 还会先查最近变动短路。',
  },
  {
    value: 'fast_listall',
    label: '百度极速整树拉取（仅百度非根目录）',
    suitable: '仅百度网盘（非根目录）',
    plainHint: '用百度专属 listall 接口按时间水位增量拉取子目录，无需层层翻文件夹。',
  },
  {
    value: 'recent_poll',
    label: '站内直推 + 定时兜底（夸克 / UC / 123 / 迅雷 / 光鸭 / 115 离线）',
    suitable: '夸克 / UC / 123 / 迅雷 / 光鸭 / 115 离线目录',
    plainHint: '本系统转存/离线完会自动直推定向快扫，平时按轮询周期轻扫目录兜底外部上传与 115 离线落盘文件。',
  },
  {
    value: 'full_poll',
    label: '标准全树轮询（兼容排查）',
    suitable: '所有网盘 & 本地目录通用',
    plainHint: '每次定时把全部子目录完整扫描一遍；最稳不漏文件但请求最多，仅异常排查兜底使用。',
  },
]

/** v3.3.0 WP-6: 极简 2 项下拉选项（兼容存量 7 枚举回显） */
export const MONITOR_MODE_SIMPLE_OPTIONS: MonitorModeOptionMeta[] = MONITOR_MODE_META.filter(
  (m) => m.value === 'auto' || m.value === 'full_poll',
)

export function isCloud115OfflineDir(dirPath?: string | null): boolean {
  const norm = '/' + String(dirPath || '').trim().replace(/^\/+|\/+$/g, '')
  const low = norm.toLowerCase()
  return ['/云下载', '/离线下载', '/离线磁力', '/lixian'].some((root) => low === root || low.startsWith(`${root}/`))
}

export function getMonitorModeMeta(mode?: string | null): MonitorModeOptionMeta {
  return MONITOR_MODE_META.find((m) => m.value === mode) || MONITOR_MODE_META[0]
}

/** 分类规则所属媒体类型 */
export type CategoryMediaType = 'movie' | 'tv'

// ---------------------------------------------------------------- 监控源

export type MonitorSourceItem = {
  id: number
  name: string
  /** account 网盘账号 / local 本地目录 */
  source_type: string
  account_name: string | null
  dir_path: string
  source_path?: string | null
  watch_path?: string | null
  recursive: boolean
  poll_seconds: number
  monitor_mode?: MonitorMode
  drive_type?: string | null
  effective_strategy?: string
  effective_strategy_label?: string
  effective_strategy_hint?: string
  last_strategy_used?: string | null
  last_strategy_detail?: string | null
  last_pruned_dirs?: number
  last_fast_skipped?: boolean
  next_full_reconcile_at?: number | null
  local_watch_active?: boolean
  life_active_channel?: string | null
  settle_scans?: number
  video_exts: string | null
  exclude_keywords: string | null
  enabled: boolean
  last_scan_at: string | null
  last_scan_summary: string | null
  last_error: string | null
  created_at: string | null
  updated_at: string | null
}

export type MonitorSourcePayload = {
  name: string
  source_type: MonitorSourceType
  /** 仅 source_type=account 时提交 */
  account_name?: string
  dir_path: string
  recursive: boolean
  poll_seconds: number
  monitor_mode?: MonitorMode
  settle_scans?: number
  video_exts: string | null
  exclude_keywords: string | null
  enabled: boolean
}

export type MonitorSourceCreatePayload = MonitorSourcePayload

export type MonitorSourceUpdatePayload = Partial<MonitorSourcePayload>

/** 立即扫描返回的单个文件 */
export type ScanPreviewFile = {
  fid: string
  name: string
  rel_path: string
  size: number
  status: string
}

/** POST /monitor-organize/sources/{id}/scan 的返回 */
export type ScanPreviewResult = {
  source_id: number
  scanned_files: number
  dirs_scanned: number
  strategy_used?: string
  strategy_detail?: string
  pruned_dirs?: number
  fast_skipped?: boolean
  truncated?: boolean
  max_walk_dirs?: number
  new_files: ScanPreviewFile[]
  changed_files: ScanPreviewFile[]
  unchanged: number
  errors: string[]
}

// ---------------------------------------------------------------- 整理任务

export type OrganizeTaskItem = {
  id: number
  name: string
  source_id: number
  target_root: string
  mode: string
  conflict_policy: string
  action_type: string
  media_type: string
  dir_layout: string
  clean_empty_dirs: boolean
  dedupe_policy: string
  move_sidecars: boolean
  sidecar_exts: string | null
  /** 执行后动作，后端返回为空时是 null */
  post_actions: string[] | null
  redundant_config?: Record<string, any> | null
  wash_rules?: MonitorWashRules | null
  no_new_dirs: boolean
  use_tmdb: boolean
  max_works_per_run: number
  movie_dir_template: string | null
  tv_dir_template: string | null
  season_folder_template: string | null
  movie_rename_template: string | null
  tv_rename_template: string | null
  ai_enabled: boolean
  period_tag: boolean
  variety_episode_mode?: VarietyEpisodeMode | null
  variety_extra_policy?: VarietyExtraPolicy | null
  variety_extra_keywords?: string[] | null
  exclude_keywords?: string[] | null
  tmdb_season_skip_unmatched?: boolean
  words_replace: string | null
  refresh_config: string | null
  enabled: boolean
  last_run_at: string | null
  last_error: string | null
  created_at: string | null
  updated_at: string | null
}

export type OrganizeTaskPayload = {
  name: string
  source_id: number
  target_root: string
  mode: MonitorOrganizeRunMode
  conflict_policy: MonitorConflictPolicy
  action_type: MonitorTaskActionType
  media_type: MonitorTaskMediaType
  dir_layout: MonitorDirLayout
  clean_empty_dirs: boolean
  dedupe_policy: MonitorDedupePolicy
  move_sidecars: boolean
  sidecar_exts: string | null
  post_actions: MonitorPostAction[]
  redundant_config?: Record<string, any> | null
  wash_rules?: MonitorWashRules | null
  no_new_dirs: boolean
  use_tmdb: boolean
  max_works_per_run: number
  movie_dir_template: string | null
  tv_dir_template: string | null
  season_folder_template: string | null
  movie_rename_template: string | null
  tv_rename_template: string | null
  ai_enabled: boolean
  period_tag: boolean
  variety_episode_mode?: VarietyEpisodeMode | null
  variety_extra_policy?: VarietyExtraPolicy | null
  variety_extra_keywords?: string[] | null
  exclude_keywords?: string[] | string | null
  tmdb_season_skip_unmatched?: boolean
  words_replace: string | null
  /**
   * 刷库钩子配置（JSON 字符串）。页面暂不提供编辑入口，且刻意不随保存提交：
   * 后端 PATCH 用 exclude_unset，不传就保持原值，避免在页面里把它清空。
   */
  refresh_config?: string | null
  enabled: boolean
}

export type VarietyEpisodeMode = 'per_period' | 'per_file' | 'slot' | 'tmdb_season'

export type VarietyExtraPolicy = 'same_season' | 'season00' | 'exclude'

export type VarietyEpisodeModeOut = {
  mode: VarietyEpisodeMode
  source: string
  supported: string[]
  description: string
  extra_policy?: VarietyExtraPolicy
  extra_keywords?: string[]
  supported_extra_policies?: string[]
  default_extra_keywords?: string[]
  extra_policy_description?: string
}

export type EpisodeModeUpdatePayload = {
  mode?: VarietyEpisodeMode
  extra_policy?: VarietyExtraPolicy
  extra_keywords?: string[] | string
}

export type RenumberStrategy = 'date_seq' | 'slot' | 'sequential'

export type RenumberPayload = {
  root: string
  account_name?: string | null
  dry_run: boolean
  strategy: RenumberStrategy
  extra_policy?: VarietyExtraPolicy
  extra_keywords?: string[] | null
  title_override?: string | null
  season_override?: number | null
  max_depth?: number
  max_dirs?: number
  stop_after?: number
  async_mode?: boolean
}

export type RenumberResultItem = {
  dir: string
  dst_dir?: string
  old: string
  new: string
  fid: string
  dst_path: string
  action?: 'rename' | 'move_specials' | 'exclude' | string
  move_to_specials?: boolean
  error?: string
}

export type RenumberResult = {
  ok: boolean
  dry_run: boolean
  strategy?: RenumberStrategy
  extra_policy?: VarietyExtraPolicy
  root: string
  account_name: string
  dirs_scanned: number
  files_seen: number
  changed: number
  moved_to_specials?: number
  excluded?: number
  skipped: number
  failed: number
  cancelled?: boolean
  items: RenumberResultItem[]
}

export type RenumberJobStatus = {
  ok?: boolean
  async?: boolean
  job_id: string
  action: 'preview' | 'apply' | string
  root: string
  account_name: string
  strategy: RenumberStrategy
  extra_policy?: VarietyExtraPolicy
  dry_run: boolean
  status: 'running' | 'success' | 'failed' | 'cancelled' | string
  finished: boolean
  stage: string
  done: number
  total: number
  current_file: string
  message: string
  dirs_scanned: number
  files_seen: number
  changed: number
  moved_to_specials?: number
  excluded?: number
  skipped: number
  failed: number
  cancelled: boolean
  cancel_requested: boolean
  recent_items?: RenumberResultItem[]
  result?: RenumberResult | null
  error?: string | null
  started_at?: string | null
  updated_at?: string | null
  finished_at?: string | null
}

export type RenumberState = {
  running: boolean
  active_jobs: RenumberJobStatus[]
}

export type OrganizeTaskCreatePayload = OrganizeTaskPayload

export type OrganizeTaskUpdatePayload = Partial<OrganizeTaskPayload>

// ---------------------------------------------------------------- 运行与计划

/** 计划表明细（RunDetailOut.items） */
export type OrganizePlanItem = {
  id: number
  run_id: number
  file_record_id: number | null
  fid: string
  origin_name: string
  origin_path: string | null
  action: string
  status: string
  media_type: string | null
  title: string | null
  year: number | null
  season: number | null
  episode: number | null
  episode_range?: string | null
  tmdb_id: number | null
  category: string | null
  target_dir: string | null
  target_name: string | null
  identify_stage: string | null
  is_override?: boolean
  quality_flag?: string | null
  reason: string | null
  error: string | null
}

export type PlanItemOverridePayload = {
  media_type?: MonitorTaskMediaType
  title?: string | null
  year?: number | null
  season?: number | null
  episode?: number | null
  tmdb_id?: number | null
  category?: string | null
  skip?: boolean
  locked?: boolean
  note?: string | null
}

export type BatchOverridePayload = {
  item_ids: number[]
  media_type?: MonitorTaskMediaType
  title?: string | null
  year?: number | null
  season?: number | null
  tmdb_id?: number | null
  category?: string | null
  skip?: boolean
  locked?: boolean
  note?: string | null
}

export type MonitorOverrideItem = {
  id: number
  task_id: number
  file_record_id: number | null
  fid: string
  origin_name: string | null
  media_type: string | null
  title: string | null
  year: number | null
  season: number | null
  episode: number | null
  episode_range?: string | null
  tmdb_id: number | null
  category: string | null
  skip: boolean
  locked: boolean
  note: string | null
  updated_at: string | null
}

export type BoardSeason = {
  season: number
  items: OrganizePlanItem[]
}

export type BoardWork = {
  work_key: string
  media_type: string
  title: string
  year: number | null
  tmdb_id: number | null
  category: string | null
  file_count: number
  needs_confirm: number
  override_count: number
  quality_flags: string[]
  seasons: BoardSeason[]
}

export type BoardPrecheck = {
  total: number
  planned: number
  needs_confirm: number
  skipped: number
  override_count: number
  unmatched: number
  tmdb_unmatched?: number
  unmatched_label?: string
  ambiguous: number
  mismatch: number
  warnings: string[]
}

export type IdentifyOverridePayload = {
  title: string
  year?: number | null
  tmdb_id?: number | null
  media_type?: 'movie' | 'tv'
  season?: number | null
  episode?: number | null
  save_as_identify_word?: boolean
  identify_word_pattern?: string | null
  archive_unindexed_as_is?: boolean
}

export type CustomNamingTemplate = {
  id: string
  name: string
  tv_template: string
  movie_template: string
}

export type NamingCenterAdvancedConfig = {
  naming_style_preset: 'standard' | 'multi_version' | 'custom'
  tv_special_policy: 'season00' | 'same_season' | 'exclude'
  allow_hdr_variants_coexist: boolean
  restore_disguised_iso: boolean
  custom_naming_templates?: CustomNamingTemplate[]
  active_custom_template_id?: string | null
}

export type NamingCenterAdvancedPayload = Partial<NamingCenterAdvancedConfig>

export type MediaHeaderProbeResult = {
  ok: boolean
  embedded_title: string
  disguised_ext: string | null
  container: string
  bytes_read: number
  tool_used: string
  error: string
}

export type VisionIdentifyResult = {
  title: string
  alt_title: string
  media_type: 'movie' | 'tv' | string
  year: number | null
  season: number | null
  episode: number | null
  confidence: number
  reason: string
  model_used: string
  frames_used: number
  header_title: string
  disguised_ext: string | null
  candidates: IdentifyCandidate[]
  learned_alias_hit?: boolean
}

export type IdentifyCacheStats = {
  total: number
  total_hits: number
  hit_rate: number
  oldest_at: string | null
  ttl_days: number
  session_hits?: number
  session_misses?: number
}

export type IdentifyCachePurgeResult = {
  deleted: number
  remaining: number
  older_than_days: number
}

export type RunBoardResult = {
  run_id: number
  task_id: number
  status: string
  mode: string
  works: BoardWork[]
  precheck: BoardPrecheck
}

export type StopTaskResult = {
  task_id: number
  stopped: boolean
  run_id: number | null
  message: string
}

/** 运行记录（列表项） */
export type OrganizeRunItem = {
  id: number
  task_id: number
  source_id: number | null
  mode: string
  status: string
  trigger: string | null
  message: string | null
  stats_json: string | OrganizeRunStats | null
  started_at: string | null
  finished_at: string | null
}

/** 单次运行详情（含日志与计划明细） */
export type OrganizeRunDetail = OrganizeRunItem & {
  log_text: string | null
  items: OrganizePlanItem[]
}

/** stats_json 解析后的结构（见 services/monitor_organize/runner.py 初始化处） */
export type OrganizeRunStats = {
  cleaned_dirs?: number
  sidecars_moved?: number
  redundant_moved?: number
  post_failed?: boolean
  scanned_files?: number
  new_files?: number
  changed_files?: number
  movies?: number
  tv?: number
  planned?: number
  needs_confirm?: number
  applied?: number
  skipped?: number
  failed?: number
  dirs_scanned?: number
  works?: number
  errors?: string[]
  progress_phase?: 'scan' | 'identify' | 'apply' | 'post_actions' | 'done' | string
  progress_label?: string
  progress_done?: number
  progress_total?: number
  progress_file?: string
}

// ---------------------------------------------------------------- 分类规则

/**
 * 规则命中条件：三个键都可选，键与键是「与」，列表内部是「或」；
 * match 为空表示兜底规则（必然命中），每种 media_type 的最后一条应当是兜底规则。
 */
export type CategoryRuleMatch = {
  genre_ids?: number[]
  original_language?: string[]
  origin_country?: string[]
  [key: string]: unknown
}

export type CategoryRuleItem = {
  name: string
  target: string
  match: CategoryRuleMatch | null
}

/** GET/PUT /monitor-organize/category-rules 的结构 */
export type CategoryRules = {
  movie: CategoryRuleItem[]
  tv: CategoryRuleItem[]
}

/** PUT 可只传其中一组 */
export type CategoryRulesPayload = {
  movie?: CategoryRuleItem[]
  tv?: CategoryRuleItem[]
}

// ---------------------------------------------------------------- 识别测试

export type IdentifyTestPayload = {
  filename: string
  parent_dir?: string
  media_type?: MonitorTaskMediaType
  use_tmdb?: boolean
  ai_enabled?: boolean
}

export type IdentifyCandidate = Record<string, unknown>

export type IdentifyTestResult = {
  filename: string
  cleaned_name: string
  title: string | null
  title_alt: string | null
  /** "movie" | "episode"，识别不出类型时为空串 */
  type: string
  year: number | null
  season: number | null
  episode: number | null
  episode_range?: string | null
  screen_size: string | null
  media_type: string | null
  tmdb_id: string | null
  /** rule / tmdb / ai / none */
  stage: string | null
  confidence: number
  needs_confirm: boolean
  is_pack: boolean
  reason: string
  folder_name: string
  file_name: string
  candidates: IdentifyCandidate[]
  learned_alias_hit?: boolean
}

// ---------------------------------------------------------------- AI 兜底识别配置

export type AIConfigItem = {
  enabled: boolean
  available: boolean
  source: 'db' | 'env' | 'default' | string
  provider_preset: string
  base_url: string
  model: string
  vision_model?: string
  effective_vision_model?: string
  vision_capable?: 'unknown' | 'supported' | 'unsupported' | string
  has_api_key: boolean
  api_key_masked: string
  api_key_source: 'db' | 'env' | 'none' | string
  timeout: number
  min_confidence: number
  max_candidates: number
  extra_prompt: string
  updated_at?: string | null
  updated_by?: string | null
}

export type AIConfigUpdatePayload = {
  enabled?: boolean
  provider_preset?: string
  base_url?: string
  model?: string
  vision_model?: string
  api_key?: string
  clear_api_key?: boolean
  timeout?: number
  min_confidence?: number
  max_candidates?: number
  extra_prompt?: string
}

export type AIConfigTestPayload = {
  base_url?: string
  model?: string
  vision_model?: string
  api_key?: string
  timeout?: number
  extra_prompt?: string
  probe_vision?: boolean
}

export type AIConfigTestResult = {
  ok: boolean
  latency_ms: number
  model: string
  vision_model?: string
  vision_capable?: 'unknown' | 'supported' | 'unsupported' | string
  vision_note?: string
  sample?: string
  error?: string | null
  message: string
  raw_reply: string
  parsed: Record<string, unknown> | null
}

export type AIModelsFetchPayload = {
  base_url?: string
  api_key?: string
  timeout?: number
}

export type AIModelsFetchResult = {
  ok: boolean
  models: string[]
  error?: string | null
  message: string
}

// ---------------------------------------------------------------- 全局自定义识别词（v2.39.10）

export type GlobalIdentifyWordRuleType = 'ignore' | 'replace' | 'regex_replace' | 'tmdb_bind' | 'ep_offset'

export type TmdbEpisodeGroupItem = {
  id: string
  name: string
  type: number
  episode_count: number
  group_count: number
  description?: string
}

export type TmdbEpisodeGroupsOut = {
  tmdb_id: number
  configured?: boolean
  groups: TmdbEpisodeGroupItem[]
}

export type GlobalIdentifyWordRule = {
  id: string
  enabled: boolean
  rule_type: GlobalIdentifyWordRuleType
  pattern: string
  replacement: string
  tmdb_id: number | null
  media_type: 'auto' | 'tv' | 'movie'
  season: number | null
  episode_group_id?: string | null
  episode_offset: number
  note: string
}

export type GlobalIdentifyWordsOut = {
  rules: GlobalIdentifyWordRule[]
}

export type LearnedAliasItem = {
  id: string
  alias_key: string
  raw_alias: string
  tmdb_id: number
  media_type: 'movie' | 'tv' | string
  title: string
  year: number | null
  hit_count: number
  ambiguous: boolean
  created_at: string
  updated_at: string
  last_hit_at: string | null
}

export type LearnedAliasesSnapshot = {
  auto_learn_enabled: boolean
  total_saved_ai_calls: number
  total_items: number
  max_items: number
  max_blocked: number
  items: LearnedAliasItem[]
  blocked_keys: string[]
}
