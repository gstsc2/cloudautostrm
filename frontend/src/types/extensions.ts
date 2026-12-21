export type ConfigFieldItem = {
  key: string
  label?: string
  description?: string
  input_type?: 'text' | 'textarea' | 'password' | 'switch' | 'number'
  required?: boolean
  secret?: boolean
  placeholder?: string
  default?: any
}

export type DriveTypeItem = {
  code: string
  drive_name: string
  class_name: string
  config_format: 'raw' | 'kv'
  default_config: Record<string, any>
  config_fields: ConfigFieldItem[]
  supports_sign_in?: boolean
  sign_in_note?: string
}

export type DriveScanProfileItem = {
  drive_type: string
  display_name: string
  default_rps: number
  min_rps: number
  max_rps: number
  default_concurrency: number
  max_concurrency: number
  batch_commit_dirs: number
  batch_commit_items: number
  page_size_hint: number
  rate_limit_cooldown_sec: number
  risk_cooldown_sec: number
  supports_mtime_prune: boolean
  strategy_note: string
}

export type Cloud189FamilyItem = {
  family_id: string
  remark_name: string
  type?: number | null
  user_role?: number | null
  count?: number | null
  create_time?: string
}

export type DriveAccountProfile = {
  drive_type?: string
  drive_name?: string
  nickname?: string
  username?: string
  used_space?: number | null
  total_space?: number | null
  member_type?: string | null
  member_status?: string | Record<string, any> | null
  capacity_supported?: boolean | null
  capacity_reason?: string | null
  raw?: Record<string, any> | null
}

export type DriveAccountLsdirCacheStatus = {
  account_id: number
  drive_type?: string
  status: 'idle' | 'queued' | 'running' | 'completed' | 'failed' | 'interrupted' | string
  kind?: string
  source?: string
  savepath?: string
  target_dirs?: number
  queued_at?: string | null
  started_at?: string | null
  updated_at?: string | null
  finished_at?: string | null
  scanned_dirs?: number
  cached_items?: number
  current_path?: string
  pending_dirs?: number
  duration_ms?: number
  waiting?: boolean
  pending_count?: number
  last_error?: string | null
}

export type DriveAccountRole = 'standalone' | 'master' | 'sub_player' | 'cas_backup'
export type MasterPlaybackPolicy = 'master_fallback_only' | 'master_storage_only' | 'master_active'
export type OffloadMode = 'auto' | 'post_ingest_mirror' | 'jit' | 'existing_only' | 'mirror_only'
export type Cloud189StorageSpace = 'personal' | 'family'

export type DriveAccountItem = {
  id: number
  name: string
  drive_type: string
  config: Record<string, any>
  profile: DriveAccountProfile
  enabled: boolean
  is_default: boolean
  priority?: number
  capacity_warning_threshold: number
  refs_updated?: Record<string, number> | null
  token_pending?: boolean | null
  used_space?: number | null
  total_space?: number | null
  usage_ratio?: number | null
  free_ratio?: number | null
  inflight?: number
  cooldown_until?: string | null
  consecutive_failures?: number
  runtime_status?: string | null
  probe_fail_count?: number | null
  last_checked_at?: string | null
  profile_updated_at?: string | null
  last_error?: string | null
  has_302_path?: boolean
  lsdir_cache_base_path?: string | null
  lsdir_cache_static_base_path?: string | null
  strm_scan_base_path?: string | null
  lsdir_cache_file_total?: number
  lsdir_cache_updated_at?: string | null
  lsdir_cache_refresh?: DriveAccountLsdirCacheStatus | null
  life_cursor_ts?: number | null
  life_active_channel?: string | null
  life_in_web_fallback?: boolean
  supports_sign_in?: boolean
  account_group?: string
  dl2_weight?: number
  dl2_max_qps?: number
  dl2_daily_redirect_limit?: number
  has_proxy?: boolean
  proxy_url_masked?: string
  dl2_in_cooldown?: boolean
  dl2_cooldown_remaining_s?: number
  dl2_daily_redirects?: number
  dl2_quota_exhausted?: boolean
  dl2_last_error?: string
  dl2_vip_limited?: boolean
  share_recently_restricted?: boolean
  share_restricted_until_unix?: number
  dl2_throttled?: boolean
  dl2_throttle_detail?: string
  dl2_daily_streamed_bytes?: number
  capacity_unknown?: boolean
  share_restricted?: boolean
  share_restricted_reason?: string
  share_cooldown_remaining_sec?: number
  active_strict_leases?: number
  cooldown_leases_count?: number
  risk_frozen?: boolean
  risk_freeze_remaining_sec?: number
  account_role?: DriveAccountRole
  master_account_id?: number | null
  master_account_ids?: number[]
  master_playback_policy?: MasterPlaybackPolicy
  offload_mode?: OffloadMode
  replica_cache_dir?: string
  replica_quota_gb?: number
  storage_space?: Cloud189StorageSpace
  created_at: string
  updated_at: string
}

export type BulkDriveProbeStatus = {
  ok?: boolean
  already_running?: boolean
  running: boolean
  job_id?: string | null
  total: number
  done: number
  ok_count?: number
  failed: number
  current_account?: string
  started_at?: string | null
  finished_at?: string | null
  message?: string
}

export type DriveAccountBatchActionPayload = {
  account_ids: number[]
  action: 'enable' | 'disable' | 'probe' | 'update_routing' | 'delete'
  expected_revision?: string
  expected_policy_revision?: number
  priority?: number | null
  dl2_weight?: number | null
  dl2_max_qps?: number | null
  dl2_daily_redirect_limit?: number | null
  account_group?: string | null
  proxy_url?: string | null
  clear_proxy?: boolean
  force_delete?: boolean
  account_role?: DriveAccountRole | null
  master_account_id?: number | null
  master_playback_policy?: MasterPlaybackPolicy | null
  offload_mode?: OffloadMode | null
  replica_cache_dir?: string | null
  replica_quota_gb?: number | null
  storage_space?: Cloud189StorageSpace | null
}

export type DriveAccountBatchImportItem = {
  name: string
  drive_type: string
  cookie?: string
  config?: Record<string, any>
  enabled?: boolean
  priority?: number
  capacity_warning_threshold?: number
}

export type DriveAccountBatchImportPayload = {
  items: DriveAccountBatchImportItem[]
  skip_existing?: boolean
  probe_after_import?: boolean
}

export type DriveAccountLsdirCacheRefreshResult = {
  account_id: number
  cleared: number
  queued: boolean
  base_path?: string | null
  reason?: string | null
  static_requested?: boolean
  static_queued?: boolean
  static_skipped_reason?: string | null
  refresh_status?: DriveAccountLsdirCacheStatus | null
}

export type DriveAccountProbeScheduler = {
  enabled: boolean
  crontab: string
  timezone: string
  enabled_only: boolean
  sign_in_enabled: boolean
}

export type DriveAccountAuthMethod = 'captcha' | 'sms' | 'qrcode'

export type DriveAccountAuthChallenge = {
  account_id: number
  drive_type: string
  method: DriveAccountAuthMethod
  session_id: string
  payload?: Record<string, any>
}

export type DriveAccountSignInJob = {
  status: string
  message?: string | null
  result?: Record<string, any> | null
  error?: { message?: string } | null
}

export type PluginTriggerType = 'cas' | 'sync' | 'organize' | 'schedule'

export const PLUGIN_CATEGORIES = [
  '整理与清洗',
  '通知与播报',
  '媒体库与挂载',
  '账本与记录',
  '定时与签到',
  '联动与工具',
] as const

export type PluginItem = {
  id: number
  plugin_key: string
  module_name: string
  source_type: string
  version?: string | null
  installed: boolean
  discovered_at: string
  enabled: boolean
  priority: number
  runtime_status?: string | null
  last_checked_at?: string | null
  last_error?: string | null
  config: Record<string, any>
  config_fields: ConfigFieldItem[]
  default_task_config: Record<string, any>
  task_config_fields: ConfigFieldItem[]
  category?: string
  trigger_type?: PluginTriggerType
  cron?: string | null
}
