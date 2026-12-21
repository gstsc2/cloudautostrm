import type { CustomNamingTemplate } from './monitorOrganize'

export type OrganizeStorageKind = 'cloud' | 'local'
export type OrganizeSourceKind = 'drama' | 'monitor'
export type OrganizeRecordStatus = 'success' | 'needs_confirm' | 'failed' | 'skipped'
export type OrganizeIdentifySource = 'rule' | 'tmdb' | 'ai_hit' | 'ai_miss' | 'manual'
export type ThoroughDeleteMode = 'record_only' | 'record_and_media' | 'thorough'

export interface OrganizeRecordItem {
  record_id: string
  raw_id: number
  source_kind: OrganizeSourceKind
  source_label: string
  task_id: number | null
  task_name: string
  run_id: number
  storage_kind: OrganizeStorageKind
  storage_label: string
  account_id: number | null
  account_name: string
  drive_type: string
  fid: string
  origin_name: string
  origin_path: string
  target_dir: string
  target_name: string
  target_path: string
  action: string
  status: OrganizeRecordStatus
  raw_status: string
  media_type: string
  title: string
  year: number | null
  season: number | null
  episode: number | null
  tmdb_id: number | null
  category: string
  file_size: number
  identify_stage?: string
  identify_source?: OrganizeIdentifySource
  reason: string
  created_at: string | null
}

export interface OrganizeWorkGroup {
  work_key: string
  title: string
  year: number | null
  tmdb_id: number | null
  media_type: string
  category: string
  storage_kind: OrganizeStorageKind
  storage_label: string
  account_name: string
  drive_type: string
  item_count: number
  total_size: number
  needs_confirm_count: number
  failed_count: number
  ai_hit_count?: number
  ai_miss_count?: number
  identify_sources?: OrganizeIdentifySource[]
  latest_at: string | null
  source_labels: string[]
  record_ids: string[]
  target_dir: string
  sample_items: OrganizeRecordItem[]
}

export interface OrganizeRecordsCounts {
  all: number
  cloud: number
  local: number
  needs_confirm: number
  failed: number
  skipped?: number
  today: number
  today_success?: number
  ai_fallback?: number
  ai_hit?: number
  ai_miss?: number
}

export interface OrganizeWorkItemsResponse {
  work_key: string
  items: OrganizeRecordItem[]
  total: number
  truncated: boolean
}

export interface OrganizeRecordsResponse {
  group_by: 'item' | 'work'
  total: number
  page: number
  page_size: number
  counts: OrganizeRecordsCounts
  accounts: string[]
  items: OrganizeRecordItem[]
  works: OrganizeWorkGroup[]
}

export interface ThoroughDeletePreviewResult {
  mode: ThoroughDeleteMode
  record_count: number
  cloud_files: Array<{ account_name: string; path: string; fid: string }>
  cloud_file_count: number
  local_files: string[]
  local_file_count: number
  strm_files: string[]
  strm_file_count: number
  related_tasks: Array<{ id: number; taskname: string; enabled: boolean; savepath: string }>
  blocked_by_protection?: boolean
  protected_conflicts?: Array<{ path: string; protected_root: string; reason: string }>
  exceeds_batch_limit?: boolean
  max_batch?: number
  dir_count?: number
  recursive_file_count?: number
  recursive_total_bytes?: number
  has_non_empty_dir?: boolean
  requires_permanent_confirm?: boolean
  permanent_drive_types?: string[]
  will_soft_delete?: boolean
  soft_delete_drive_types?: string[]
  delete_semantics?: string
  supports_recycle?: boolean
  warnings: string[]
}

export interface ThoroughDeleteExecuteResult {
  ok: boolean
  mode: ThoroughDeleteMode
  deleted_records: number
  deleted_cloud: number
  deleted_local: number
  deleted_strm: number
  cache_evicted: number
  paused_tasks: string[]
  errors: string[]
}

export type ManualNamingPreset = 'global' | 'standard' | 'multi_version' | 'magic_regex' | 'custom'
export type ManualVarietyMode = 'global' | 'date_seq' | 'slot' | 'tmdb_season' | 'keep_name'
export type ManualVarietyExtraPolicy = '' | 'same_season' | 'season00' | 'exclude'

export interface ManualOrganizeItemInput {
  path?: string
  origin_path?: string
  name?: string
  origin_name?: string
  fid?: string
  record_id?: string
  is_dir?: boolean
  size?: number
}

export interface ManualOrganizeItemOverride {
  origin_path: string
  confirm?: boolean
  season?: number | null
  episode?: number | null
}

export interface ManualOrganizePayload {
  storage_kind: OrganizeStorageKind
  account_id?: number | null
  account_name?: string
  action: 'auto' | 'move' | 'rename' | 'hardlink' | 'symlink' | 'copy'
  target_root?: string
  media_type?: string
  title?: string
  year?: number | null
  season?: number | null
  episode?: number | null
  episode_offset?: string
  part?: string
  version_tag?: string
  tmdb_id?: number | null
  category?: string
  naming_preset?: ManualNamingPreset
  custom_tv_template?: string
  custom_movie_template?: string
  magic_regex_key?: string
  variety_mode?: ManualVarietyMode
  variety_extra_policy?: ManualVarietyExtraPolicy
  exclude_keywords?: string[] | string
  tmdb_season_skip_unmatched?: boolean
  classify_by_type?: boolean
  classify_by_category?: boolean
  min_file_size_mb?: number
  sync_strm?: boolean
  scrape_nfo?: boolean
  save_as_identify_word?: boolean
  identify_word_pattern?: string
  async_mode?: boolean
  items: ManualOrganizeItemInput[]
  item_overrides?: ManualOrganizeItemOverride[]
}

export interface ManualOrganizePlanRow {
  fid: string
  record_id: string
  origin_name: string
  origin_path: string
  target_dir: string
  target_name: string
  target_path: string
  media_type: string
  title: string
  year: number | null
  season: number | null
  orig_episode: number | null
  episode: number | null
  category?: string
  excluded?: boolean
  excluded_reason?: string
  needs_confirm?: boolean
  confirmed_by_user?: boolean
  candidate_season?: number | null
  candidate_episode?: number | null
  candidate_target_name?: string
  candidate_target_path?: string
  confidence?: number
  match_reason?: string
  tmdb_title?: string
  tmdb_air_date?: string
  conflict: boolean
  conflict_reason: string
  status?: 'success' | 'skipped' | 'failed'
  message?: string
}

export interface ManualOrganizePreviewResult {
  storage_kind: OrganizeStorageKind
  action: string
  total: number
  conflict_count: number
  excluded_count?: number
  needs_confirm_count?: number
  expanded_dir_count?: number
  filtered_small_count?: number
  truncated?: boolean
  recommend_async?: boolean
  warnings?: string[]
  items: ManualOrganizePlanRow[]
}

export interface ManualOrganizeJobSnapshot {
  job_id: string
  namespace: string
  name: string
  status: 'queued' | 'running' | 'completed' | 'failed' | 'cancelled'
  finished: boolean
  stoppable: boolean
  cancel_requested: boolean
  stage: string
  done: number
  total: number
  message: string
  error: string | null
  result?: ManualOrganizeApplyResult | null
  started_at?: string | null
  finished_at?: string | null
}

export interface ManualOrganizeApplyResult {
  ok: boolean
  async?: boolean
  job_id?: string
  job?: ManualOrganizeJobSnapshot
  batch_id?: number | null
  storage_kind: OrganizeStorageKind
  action: string
  succeeded: number
  skipped: number
  failed: number
  stopped?: boolean
  results: ManualOrganizePlanRow[]
  scrape?: ManualScrapeResult
}

export interface ManualOrganizeTargetPreset {
  label: string
  path: string
  storage_kind: OrganizeStorageKind
  account_id: number | null
  account_name: string
  source: string
}

export interface ManualOrganizeOptionsResponse {
  target_presets: ManualOrganizeTargetPreset[]
  magic_regex_rules: Array<{ key: string; label: string }>
  custom_naming_templates?: CustomNamingTemplate[]
  auto_async_threshold: number
  global_naming: {
    movie_dir: string
    tv_dir: string
    season_folder: string
    movie_file: string
    tv_file: string
    variety_mode: string
    variety_extra_policy: string
  }
}

export interface ManualOrganizeStateResponse {
  running: boolean
  active_job: ManualOrganizeJobSnapshot | null
  latest_job: ManualOrganizeJobSnapshot | null
  jobs: ManualOrganizeJobSnapshot[]
}

export interface OrganizeBatchItem {
  batch_id: number
  source_module: 'manual_organize' | 'library_repair'
  source_label: string
  storage_kind: OrganizeStorageKind
  account_id: number | null
  account_name: string
  action: string
  summary: string
  status: string
  succeeded: number
  failed: number
  move_count: number
  can_rollback: boolean
  rolled_back: boolean
  rollback_partial?: boolean
  remaining_count?: number
  created_at: string | null
  sample_moves: Array<{ origin_path: string; target_path: string; rolled_back?: boolean; rollback_error?: string }>
  moves?: Array<{ origin_path: string; target_path: string; rolled_back?: boolean; rollback_error?: string }>
}

export interface OrganizeBatchRollbackResult {
  ok: boolean
  batch_id: number
  source_module: string
  storage_kind: OrganizeStorageKind
  restored: number
  failed: number
  errors: string[]
  message: string
}

export interface ManualScrapePayload {
  storage_kind: OrganizeStorageKind
  account_id?: number | null
  account_name?: string
  paths: string[]
  is_dirs?: boolean[]
  media_type: 'auto' | 'movie' | 'tv'
  tmdb_id?: number | null
  title?: string
  year?: number | null
  overwrite?: boolean
  download_images?: boolean
}

export interface ManualScrapeResult {
  ok: boolean
  mode: string
  matched: number
  scraped: number
  skipped: number
  failed: number
  errors: string[]
  message: string
}

export interface StorageSourceItem {
  source_key: string
  storage_kind: OrganizeStorageKind
  account_id: number | null
  account_name: string
  drive_type: string
  label: string
  root_path: string
  runtime_status: string
  cached_entries: number
  cached_at: string | null
}

export interface StorageEntryItem {
  fid: string
  name: string
  path: string
  is_dir: boolean
  size: number
  updated_at: string | null
  children_count?: number | null
  from_cache: boolean
}

export interface StorageActiveWriteLease {
  account_key: string
  paths: string[]
  owner: string
  held_seconds: number
}

export interface StorageBrowseProfileSummary {
  drive_type: string
  display_name: string
  dir_id_mode: 'id' | 'path' | string
  root_fid: string
  risk_level: 'strict' | 'moderate' | 'relaxed' | string
  hot_ttl_sec: number
  normal_ttl_sec: number
  cold_ttl_sec: number
  dir_picker_ttl_sec: number
  min_refresh_interval_sec: number
  search_cooldown_sec: number
  max_items: number
  rate_limit_cooldown_sec: number
  risk_cooldown_sec: number
  browse_note: string
}

export interface StorageBrowseResponse {
  storage_kind: OrganizeStorageKind
  account_id?: number
  account_name?: string
  drive_type?: string
  path: string
  breadcrumbs: Array<{ name: string; path: string }>
  from_cache: boolean
  data_source?: 'live' | 'cache'
  cached_at: string | null
  cache_age_seconds?: number | null
  cache_zone?: 'hot' | 'cold' | 'normal' | 'local'
  cache_soft_ttl_seconds?: number
  cache_stale?: boolean
  freshness_action?: string
  truncated?: boolean
  cooldown_remaining_sec?: number
  browse_profile?: StorageBrowseProfileSummary
  active_writes?: StorageActiveWriteLease[]
  items: StorageEntryItem[]
}

export interface StorageSearchResponse {
  items: StorageEntryItem[]
  mode: string
  cloud_search_supported: boolean
  message: string
}
