import type { ApiJsonBody, ApiSchemas } from './openapiContractChecks'

export type RoutingOffloadMode = 'auto' | 'existing_only' | 'jit' | 'post_ingest_mirror'
export type SavedOffloadMode = RoutingOffloadMode | 'mirror_only'

// PATCH has a typed OpenAPI body. GET and PATCH return the same expanded state.
export type AccountTopology = ApiSchemas['AccountTopology'] & {
  master_playback_policy?: 'master_active' | 'master_fallback_only' | 'master_storage_only'
  offload_mode?: SavedOffloadMode
  always_proxy?: boolean
}
export type DrivePack = Omit<ApiSchemas['DrivePack'], 'auto_proxy_on_direct_failure'> & {
  auto_proxy_on_direct_failure?: boolean
}
export type RoutingDrive = AccountTopology['drive_type']
export type RoutingProxyPolicy = Omit<ApiSchemas['Deployment']['proxy'], 'lan_bandwidth_exempt'> & {
  lan_bandwidth_exempt?: boolean
}
export type RoutingDeployment = Omit<ApiSchemas['Deployment'], 'proxy' | 'lan_exempt_cidrs'> & {
  proxy: RoutingProxyPolicy
  lan_exempt_cidrs?: string[]
}
export type RoutingPolicyV2 = Omit<ApiSchemas['RoutingPolicyV2'], 'account_topology' | 'drive_packs' | 'deployment'> & {
  deployment: RoutingDeployment
  account_topology: AccountTopology[]
  drive_packs: Record<string, DrivePack>
}
export type PolicyPatch = ApiJsonBody<'/api/dl302/routing-workbench', 'patch'>

export interface ProviderCapabilities {
  strict_egress: boolean
  max_concurrent_egress_default: number
  recent_ip_history_min: number
  write_per_min: number
  write_per_hour: number
  batch_limit: number
  seed_mode: string
  remote_delete: boolean
  recycle_purge: boolean
  auto_eviction: boolean
  ua_bound: boolean
  ip_bound: boolean
  supports_rapid_quick_prep: boolean
  supports_family_shared_fid: boolean
  channels: string[]
  requires_header_compat: boolean
  supports_same_drive_share_jit: boolean
  v2_requires_referer: boolean
}

export interface CompiledPolicySnapshot extends RoutingPolicyV2 {
  effective_drives: Record<RoutingDrive, ProviderCapabilities>
  effective_accounts: Record<string, {
    enabled: boolean
    proxy: boolean
    always_proxy?: boolean
    max_egress: number
    ip_history_min: number
  }>
  warnings: string[]
}

export interface RoutingOutcomeMetrics {
  link_delivery_rate: number | null
  confirmed_playback_rate: number | null
  feedback_coverage_rate: number | null
  unknown_rate: number | null
  policy_reject_rate: number | null
  upstream_error_rate: number | null
  timeout_rate: number | null
}

export type DetectedProxyKind =
  | 'untrusted_proxy_with_xff'
  | 'untrusted_domain_via_private_peer'
  | 'docker_bridge_gateway'
  | 'trusted_proxy_missing_xff'
  | 'audit_503'

export interface DetectedProxyItem {
  cidr: string
  peer_cidr?: string
  kind?: DetectedProxyKind
  sample_host?: string
  hit_count?: number
  can_quick_trust?: boolean
}

export interface ProxyDetection {
  viewer_egress: string
  egress_trust: 'unknown' | 'ambiguous' | 'direct_verified' | 'trusted_proxy_verified'
  suggested_cidr: string
  requires_confirmation: boolean
  source?: 'admin_request' | 'playback_telemetry'
  playback_suggested_cidrs?: string[]
  detected_proxies?: DetectedProxyItem[]
  impact_note: string
}

export type RoutingAuthoritySource = 'go_authority' | 'ledger_db'

export interface RoutingWorkbenchV2 {
  authority_source?: RoutingAuthoritySource
  authority_ready?: boolean
  authority_epoch?: number
  policy_v2: RoutingPolicyV2
  compiled_policy: CompiledPolicySnapshot
  saved_revision: number
  applied_go_revision: number
  go_snapshot_synced: boolean
  go_snapshot_error: string
  readiness_summary: { ready_replicas: number; warnings: string[] }
  outcome_metrics: RoutingOutcomeMetrics
  provider_capabilities: Record<RoutingDrive, ProviderCapabilities>
  proxy_detection: ProxyDetection
}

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
  hashes?: Record<string, string> | null
  rapid_hit_drives?: string[]
  rapid_probed_drives?: string[]
  rapid_results?: Record<string, unknown>[]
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
  account_role?: string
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
  supports_cas_source?: boolean
  supports_cas_target?: boolean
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
  block_download_endpoints?: boolean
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
  strm_sidecar_mode?: 'off' | 'incremental_subtitle' | 'manual_full'
  strm_mirror_sidecars?: boolean
  strm_sidecar_categories?: ('subtitle' | 'nfo' | 'artwork')[]
  strm_sidecar_max_files?: number
  strm_sidecar_overwrite_existing?: boolean
  strm_auto_refresh_media?: boolean
  strm_source_priority: 'video_first' | 'cas_first'
  cas_workers: number
  dl2_strm_drives?: string[]
  dl2_route_strategy?: 'priority' | 'weighted_rr' | 'smart' | 'sticky_ip' | 'least_used'
  dl2_prefer_cached_account?: boolean
  dl2_default_master_policy?: 'master_fallback_only' | 'master_storage_only' | 'master_active'
  dl2_sticky_scope?: 'auto' | 'client_ip' | 'client_ip_path' | 'device_id'
  dl2_jit_timeout_sec?: number
  quark_download_api?: 'auto' | 'tv' | 'web'
  quark_intranet_transport?: 'auto' | 'redirect' | 'proxy'
  pan123_transport?: 'redirect' | 'proxy' | 'wan_proxy'
  pan123_ephemeral_play_mode?: 'auto_on_50006' | 'always' | 'off'
  guangya_transport?: 'auto' | 'redirect' | 'proxy'
  quark_play_mode?: 'all_streaming' | 'wan_streaming' | 'download'
  quark_wan_streaming_enabled?: boolean
  quark_lan_default_quality?: '4k' | 'super' | 'high' | 'low'
  quark_wan_default_quality?: '4k' | 'super' | 'high' | 'low'
  quark_streaming_fallback?: 'fallback_raw' | 'strict'
  quark_m3u8_policy?: 'auto' | 'allow' | 'fallback_raw'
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
