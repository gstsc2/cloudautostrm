export type DL302CASTask = {
  id: number
  task_id: string
  drive_type: string
  account: string
  base_path: string
  status: 'pending' | 'running' | 'pausing' | 'paused' | 'done' | 'failed' | 'cancelled'
  total_items: number
  done_items: number
  failed_items: number
  skipped_items: number
  total_bytes: number
  done_bytes: number
  current_item_id: number
  last_error: string
  created_at?: string | null
  updated_at?: string | null
  finished_at?: string | null
}

export type DL302CASTaskItem = {
  id: number
  task_id: string
  file_id: string
  file_path: string
  name: string
  size: number
  status: 'pending' | 'running' | 'done' | 'failed' | 'skipped' | 'cancelled'
  stage: string
  stage_done: number
  stage_total: number
  retry_count: number
  last_error: string
  /** dl302 casengine 的失败分类，用于展示友好的错误徽标（旧后端可能缺省） */
  error_class?: string
  rapid_drive_types: string
}

export type DL302SkippedAccount = {
  account_id: number
  name: string
  drive_type?: string
  reason?: string
}

export type DL302SupportedAccount = {
  account_id: number
  account_name: string
  drive_type: string
  drive_name: string
  enabled: boolean
  is_default: boolean
  runtime_status?: string | null
  nickname?: string | null
  username?: string | null
  has_302_path: boolean
  media_base_path?: string | null
  cache_base_path?: string | null
  strm_scan_base_path?: string | null
  credential_mode?: 'cookie' | 'tv_only' | 'missing' | string
  supports_302?: boolean
  supports_cas?: boolean
  dl2_weight?: number
  unsupported_reason?: string | null
  cas_task?: DL302CASTask | null
}

export type DL302SupportedDriver = {
  code: string
  drive_name: string
  account_count: number
  enabled_count: number
  default_account_name?: string | null
  accounts: DL302SupportedAccount[]
}

export type ProxyTarget = {
  id: string
  name: string
  type: 'fnos' | 'emby' | 'jellyfin' | 'generic'
  target_url: string
  listen_addr: string
  path_offset: number
  strm_path_map?: string
  rewrite_playback_info?: boolean
  bypass_intranet?: boolean
  bypass_cidrs?: string[]
  enabled: boolean
}

export type ReverseProxyMetrics = {
  hijack_302_hits: number
  hijack_fallbacks: number
  playbackinfo_rewrites: number
  intranet_bypasses: number
  upstream_errors: number
}

export type ReverseProxyListener = {
  host: string
  port: number
  listen_addr: string
  type: string
  target_url: string
  rewrite_playback_info?: boolean
  strm_path_map_count?: number
  listening: boolean
  error?: string | null
}

export type ReverseProxyStatus = {
  enabled: boolean
  env_mode?: 'auto' | 'on' | 'off' | string
  running: boolean
  mode: string
  listeners: ReverseProxyListener[]
  metrics?: ReverseProxyMetrics
  last_error?: string | null
  note: string
}

export type DL302Config = {
  proxy_url?: string | null
  proxy_path_offset: number
  intranet_cidrs: string[]
  auto_balance: boolean
  cas_root_dir: string
  copy_download_mode: '0' | '1'
  strm_enabled: boolean
  strm_mode: 'auto' | 'independent'
  strm_layout?: 'account' | 'flat'
  strm_root_dir: string
  strm_prefix_url?: string | null
  strm_include_cas_root_dir: boolean
  strm_embed_fid_anchor?: boolean
  strm_mirror_sidecars?: boolean
  strm_sidecar_categories?: ('subtitle' | 'nfo' | 'artwork')[]
  strm_sidecar_max_files?: number
  strm_sidecar_overwrite_existing?: boolean
  strm_auto_refresh_media?: boolean
  strm_source_priority: 'video_first' | 'cas_first'
  cas_workers: number
  dl2_strm_drives?: string[]
  dl2_route_strategy?: 'priority' | 'weighted_rr' | 'smart' | 'sticky_ip'
  dl2_prefer_cached_account?: boolean
  quark_download_api?: 'auto' | 'tv' | 'web'
  quark_intranet_transport?: 'auto' | 'redirect' | 'proxy'
  quark_play_mode?: 'all_streaming' | 'wan_streaming' | 'download'
  quark_wan_streaming_enabled?: boolean
  quark_lan_default_quality?: '4k' | 'super' | 'high' | 'low'
  quark_wan_default_quality?: '4k' | 'super' | 'high' | 'low'
  quark_streaming_fallback?: 'fallback_raw' | 'strict'
  dl2_url_token?: string
  proxy_targets: ProxyTarget[]
  strm_rebuild_job_id?: string | null
  strm_summary: {
    enabled: boolean
    mode: 'auto' | 'independent'
    prefix_ready: boolean
    root_exists: boolean
    source_account_count: number
    path_ready_account_count: number
    path_missing_account_count: number
    unsupported_account_count?: number
    cookie_missing_accounts?: DL302SkippedAccount[]
    generated_file_count: number
    generated_dir_count: number
  }
}

export type DL302StrmAccountBreakdown = {
  account_id: number
  name: string
  drive_type: string
  scan_base_paths: string[]
  cached_items: number
  generated: number
  warning?: string | null
}

export type DL302StrmGenerateResult = {
  ok: boolean
  mode: 'auto' | 'independent'
  strm_root_dir: string
  generated_files: number
  generated_dirs: number
  skipped_accounts: number
  collisions?: number
  skipped_unmanaged_cas_count?: number
  reason?: string | null
  cookie_missing_accounts?: DL302SkippedAccount[]
  empty_cache_accounts?: DL302StrmAccountBreakdown[]
  account_breakdown?: DL302StrmAccountBreakdown[]
  message: string
}

export type DL302CasGenerateResult = {
  ok: boolean
  task: DL302CASTask
  message: string
}

export type DL302CASTaskListResult = {
  tasks: DL302CASTask[]
}
