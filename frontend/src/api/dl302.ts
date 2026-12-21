import { http } from '@/api/http'
import type { DetectedProxyItem, PolicyPatch, RoutingAuthoritySource, RoutingOffloadMode, RoutingPolicyV2, RoutingWorkbenchV2, SavedOffloadMode } from '@/types/dl302'
import type { DL302CASTask, DL302CASTaskItem, DL302CASTaskListResult, DL302CasGenerateResult, DL302Config, DL302StrmGenerateResult, DL302SupportedDriver, ProxyTarget, ReverseProxyStatus } from '@/types/dl302'

export async function fetchDL302SupportedDrivers() {
  const { data } = await http.get<DL302SupportedDriver[]>('/dl302/drivers')
  return data
}

export async function fetchDL302Config() {
  const { data } = await http.get<DL302Config>('/dl302/config')
  return data
}

export async function patchDL302Config(payload: {
  proxy_url?: string | null
  proxy_path_offset?: number | null
  intranet_cidrs?: string[] | null
  auto_balance?: boolean | null
  cas_root_dir?: string | null
  copy_download_mode?: '0' | '1' | null
  strm_enabled?: boolean | null
  strm_mode?: 'auto' | 'independent' | null
  strm_layout?: 'account' | 'flat' | null
  strm_root_dir?: string | null
  strm_prefix_url?: string | null
  strm_include_cas_root_dir?: boolean | null
  strm_embed_fid_anchor?: boolean | null
  strm_sidecar_mode?: 'off' | 'incremental_subtitle' | 'manual_full' | null
  strm_mirror_sidecars?: boolean | null
  strm_sidecar_categories?: ('subtitle' | 'nfo' | 'artwork')[] | null
  strm_sidecar_max_files?: number | null
  strm_sidecar_overwrite_existing?: boolean | null
  strm_auto_refresh_media?: boolean | null
  strm_source_priority?: 'video_first' | 'cas_first' | null
  cas_workers?: number | null
  dl2_strm_drives?: string[] | null
  dl2_route_strategy?: 'priority' | 'weighted_rr' | 'smart' | 'sticky_ip' | 'least_used' | null
  dl2_prefer_cached_account?: boolean | null
  dl2_default_master_policy?: 'master_fallback_only' | 'master_storage_only' | 'master_active' | null
  dl2_sticky_scope?: 'auto' | 'client_ip' | 'client_ip_path' | 'device_id' | null
  dl2_jit_timeout_sec?: number | null
  quark_download_api?: 'auto' | 'tv' | 'web' | null
  quark_intranet_transport?: 'auto' | 'redirect' | 'proxy' | null
  pan123_transport?: 'redirect' | 'proxy' | 'wan_proxy' | null
  pan123_ephemeral_play_mode?: 'auto_on_50006' | 'always' | 'off' | null
  guangya_transport?: 'auto' | 'redirect' | 'proxy' | null
  quark_play_mode?: 'all_streaming' | 'wan_streaming' | 'download' | null
  quark_wan_streaming_enabled?: boolean | null
  quark_lan_default_quality?: '4k' | 'super' | 'high' | 'low' | null
  quark_wan_default_quality?: '4k' | 'super' | 'high' | 'low' | null
  quark_streaming_fallback?: 'fallback_raw' | 'strict' | null
  quark_m3u8_policy?: 'auto' | 'allow' | 'fallback_raw' | null
  dl2_url_token?: string | null
  proxy_targets?: Omit<ProxyTarget, 'id'> & { id?: string | null }[] | null
}) {
  const { data } = await http.patch<DL302Config>('/dl302/config', payload)
  return data
}

export type Dl2DriveSpecItem = {
  drive: string
  drive_type: string
  label: string
  mode?: 'redirect' | 'proxy' | string
  ua_bound: boolean
  follow_cdn_hop: boolean
  default_ttl: number
  note: string
}

export type Dl2RoutingAccountItem = {
  account_id: number
  account_name: string
  drive_key: string
  weight: number
  selected_count: number
  daily_streamed_bytes?: number
  success_count: number
  error_count: number
  failover_in_count: number
  error_rate: number
  avg_resolve_ms: number | null
  health_score: number
  in_cooldown: boolean
  cooldown_remaining_s: number
  quota_exhausted?: boolean
  vip_limited: boolean
  vip_limited_remaining_s: number
  last_error: string | null
}

export type Dl2StatsResult = {
  enabled: boolean
  cache_ttl: number
  cache_size: number
  supported_drives: string[]
  drive_specs?: Dl2DriveSpecItem[]
  proxy_cache?: {
    enabled: boolean
    max_bytes: number
    used_bytes: number
    entries: number
    hits: number
    misses: number
    proxied_requests: number
    proxied_bytes: number
    windowed_requests?: number
    window_bytes?: number
  }
  failover_switches?: number
  auth_alerts_sent?: number
  non_redirectable: string[]
  hits: number
  misses: number
  prewarm_hits: number
  prewarm_populated: number
  resolve_count: number
  warm_hit_ratio: number
  p50_ms: number | null
  p95_ms: number | null
  by_drive: Record<string, { hits: number; misses: number; errors: number }>
  routing?: {
    strategy: 'priority' | 'weighted_rr' | 'smart' | 'sticky_ip' | 'least_used' | string
    prefer_cached_account: boolean
    accounts: Dl2RoutingAccountItem[]
  }
  multi_account?: {
    available?: boolean
    state?: string
    master_count: number
    sub_player_count: number
    total_active_replicas: number
    total_replica_bytes: number
    pools: Array<{
      account_id: number
      name: string
      drive_type: string
      drive_key?: string
      enabled?: boolean
      master_playback_policy: string
      account_group?: string
      storage_space?: string
      sub_players: Array<{
        account_id: number
        name: string
        drive_type?: string
        enabled: boolean
        offload_mode: string
        replica_quota_gb: number
        active_replicas: number
        used_bytes: number
      }>
    }>
    jit?: Record<string, number>
    share_pool?: Record<string, number>
  }
}

export type Dl2HealthResult = {
  ok: boolean
  enabled: boolean
  cache_ttl: number
  adapter_cache_size: number
  supported_drives?: string[]
  warmed_drives: Array<{
    drive: string
    drive_type?: string
    configured?: boolean
    account_id: number | null
    account_name: string | null
    warmed: boolean
    error: string | null
  }>
  elapsed_ms: number
}

export type NativeCasEngineInfo = {
  backend: 'native' | 'dl302' | string
  native_enabled: boolean
  supported_source_drives: string[]
  supported_rapid_drives: string[]
  hash_algorithms: string[]
  hash_cache_entries: number
  local_cas_files: number
  total_tasks: number
  active_tasks: number
}

export type DL302SidecarCategory = 'subtitle' | 'nfo' | 'artwork'

export type DL302SidecarMirrorSample = {
  rel_path: string
  drive?: string
  size?: number
  account_name?: string
}

export type DL302SidecarMirrorProgress = {
  trigger?: string
  account_id?: number | null
  max_files?: number
  categories?: DL302SidecarCategory[]
  overwrite_existing?: boolean
  planned: number
  processed: number
  percent: number
  mirrored_files: number
  failed_files: number
  skipped_cooldown?: number
  skipped_circuit_break?: number
  current_file?: string
  stop_requested?: boolean
  elapsed_ms?: number
  eta_seconds?: number | null
  started_at?: string
}

export type DL302SidecarMirrorResult = {
  ok: boolean
  dry_run: boolean
  queued?: boolean
  running?: boolean
  partial_failed?: boolean
  stopped?: boolean
  trigger: string
  categories?: DL302SidecarCategory[]
  overwrite_existing?: boolean
  candidates: number
  mirrored_files: number
  skipped_existing: number
  skipped_no_strm_dir: number
  skipped_cooldown?: number
  skipped_circuit_break?: number
  skipped_too_large?: number
  failed_files: number
  total_bytes: number
  duration_ms?: number
  budget_reached: boolean
  mirrored_dirs: string[]
  samples?: DL302SidecarMirrorSample[]
  errors?: string[]
  message: string
}

export type DL302SidecarMirrorStatus = {
  running: boolean
  pending?: boolean
  pending_dirs: number
  stop_requested?: boolean
  progress?: DL302SidecarMirrorProgress | null
  last_started_at?: number | null
  last_finished_at?: number | null
  last_result?: DL302SidecarMirrorResult | null
}

export async function runDL302SidecarMirror(payload?: {
  account_id?: number | null
  dry_run?: boolean
  max_files?: number
  sync?: boolean
  categories?: DL302SidecarCategory[]
  overwrite_existing?: boolean
}) {
  const { data } = await http.post<DL302SidecarMirrorResult>('/dl302/strm/mirror-sidecars', payload || {})
  return data
}

export async function fetchDL302SidecarMirrorStatus(signal?: AbortSignal) {
  const { data } = await http.get<DL302SidecarMirrorStatus>('/dl302/strm/mirror-sidecars/status', {
    signal,
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export async function stopDL302SidecarMirror() {
  const { data } = await http.post<{ ok: boolean; running: boolean; stop_requested: boolean; message: string }>(
    '/dl302/strm/mirror-sidecars/stop',
  )
  return data
}

export async function fetchDL302CasEngine() {
  const { data } = await http.get<NativeCasEngineInfo>('/dl302/cas/engine', {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export async function fetchDl2Stats() {
  const { data } = await http.get<Dl2StatsResult>('/dl2/stats')
  return data
}

export async function fetchDl2ReverseProxyStatus() {
  const { data } = await http.get<ReverseProxyStatus>('/dl2/reverse-proxy/status', {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export async function reloadDl2ReverseProxy() {
  const { data } = await http.post<ReverseProxyStatus>('/dl2/reverse-proxy/reload')
  return data
}

export async function fetchDl2Health() {
  const { data } = await http.get<Dl2HealthResult>('/dl2/health')
  return data
}

export async function generateDL302Strm(payload?: { mode?: 'auto' | 'independent'; persist_prefix_if_empty?: boolean }) {
  const { data } = await http.post<DL302StrmGenerateResult>('/dl302/strm/generate', payload || {})
  return data
}

export async function submitDL302CasTask(
  accountId: number,
  payload?: {
    fast_compute?: boolean
    base_path?: string | null
    dir_paths?: string[] | null
    file_paths?: string[] | null
  },
) {
  const { data } = await http.post<DL302CasGenerateResult>(`/dl302/cas/accounts/${accountId}/tasks`, payload || {})
  return data
}

export async function fetchDL302CasTasks(accountId: number) {
  const { data } = await http.get<DL302CASTaskListResult>(`/dl302/cas/accounts/${accountId}/tasks`)
  return data
}

export async function fetchDL302CasTask(taskId: string) {
  const { data } = await http.get<DL302CASTask>(`/dl302/cas/tasks/${taskId}`)
  return data
}

export async function fetchDL302CasTaskItems(taskId: string) {
  const { data } = await http.get<DL302CASTaskItem[]>(`/dl302/cas/tasks/${taskId}/items`)
  return data
}

export async function pauseDL302CasTask(taskId: string) {
  const { data } = await http.post<DL302CASTask>(`/dl302/cas/tasks/${taskId}/pause`)
  return data
}

export async function resumeDL302CasTask(taskId: string) {
  const { data } = await http.post<DL302CASTask>(`/dl302/cas/tasks/${taskId}/resume`)
  return data
}

export async function cancelDL302CasTask(taskId: string) {
  const { data } = await http.post<DL302CASTask>(`/dl302/cas/tasks/${taskId}/cancel`)
  return data
}

export interface DL302CasTaskDeleteResult {
  ok: boolean
  task_id: string
  status: string
  deleted_tasks: number
  deleted_items: number
}

export interface DL302CasTaskPurgeResult {
  ok: boolean
  deleted_tasks: number
  deleted_items: number
  task_ids: string[]
  statuses: string[]
}

export async function deleteDL302CasTask(taskId: string) {
  const { data } = await http.delete<DL302CasTaskDeleteResult>(`/dl302/cas/tasks/${encodeURIComponent(taskId)}`)
  return data
}

export interface DL302CasLegacyMigrateResult {
  ok: boolean
  dry_run: boolean
  total_cas_in_cache: number
  already_managed: number
  unmanaged_count: number
  processed?: number
  converted: number
  failed: number
  sample_paths?: string[]
  items?: Array<{ path: string; ok: boolean; format?: string; reason?: string }>
  message: string
}

export async function migrateLegacyCasx(payload?: { dry_run?: boolean; limit?: number }) {
  const { data } = await http.post<DL302CasLegacyMigrateResult>('/dl302/cas/migrate-legacy', {
    dry_run: payload?.dry_run ?? true,
    limit: payload?.limit ?? 100,
  })
  return data
}

export async function purgeDL302CasTasks(payload?: { account_id?: number; statuses?: string[] }) {
  const { data } = await http.post<DL302CasTaskPurgeResult>('/dl302/cas/tasks/purge', payload || {})
  return data
}

// ---------------- STRM 目录预览与缓存刷新诊断 ----------------
export interface StrmPreviewAccountCacheItem {
  account_id: number
  account_name: string
  drive_type: string
  route_tag: string
  supports_302: boolean
  unsupported_reason: string | null
  scan_base_paths: string[]
  cache_total_entries: number
  cache_media_count: number
  last_scanned_at: string | null
  refresh_status: {
    status: string
    finished_at: string | null
    updated_at: string | null
    scanned_dirs: number
    cached_items: number
    current_path: string
    duration_ms: number
    last_error: string | null
  }
  status: 'ready' | 'empty_cache' | 'empty_scan_dir' | 'no_scan_path' | 'unsupported_cookie' | 'refreshing' | 'refresh_failed' | string
  status_message: string
}

export interface StrmPreviewDirItem {
  name: string
  rel_path: string
  strm_count: number
  child_count: number
  pending_add_count: number
  pending_update_count: number
}

export interface StrmPreviewFileItem {
  name: string
  rel_path: string
  kind: 'strm' | 'nfo' | 'mediainfo' | 'image' | 'subtitle' | 'sidecar' | 'other' | string
  size: number | null
  mtime: string | null
  url: string | null
  decoded_url: string | null
  planned_url: string | null
  disk_url: string | null
  route_tag: string
  prefix_ok: boolean
  sync_state: 'matched' | 'pending_add' | 'pending_update' | 'disk_only' | 'sidecar' | string
  previewable: boolean
  has_nfo: boolean
  has_poster: boolean
  has_mediainfo: boolean
}

export interface StrmDirectoryPreviewResult {
  view: 'disk' | 'planned'
  dir_path: string
  q: string
  breadcrumbs: Array<{ name: string; path: string }>
  config_snapshot: {
    strm_enabled: boolean
    strm_mode: 'auto' | 'independent'
    strm_layout: 'account' | 'flat'
    strm_root_dir: string
    root_exists: boolean
    strm_prefix_url: string
    effective_prefix_url: string
    prefix_ready: boolean
    dl2_strm_drives: string[]
    strm_source_priority: string
    strm_include_cas_root_dir: boolean
  }
  diff_summary: {
    planned_total: number
    disk_total: number
    matched_count: number
    pending_add_count: number
    pending_update_count: number
    disk_only_count: number
    collisions: number
    in_sync: boolean
    disk_scan_truncated: boolean
    computed?: boolean
    computing?: boolean
  }
  accounts_cache: StrmPreviewAccountCacheItem[]
  directories: StrmPreviewDirItem[]
  files: StrmPreviewFileItem[]
  total_files_in_dir: number
  truncated: boolean
}

export interface StrmFilePreviewResult {
  rel_path: string
  name: string
  kind: string
  ext: string
  size: number
  mtime: string | null
  truncated: boolean
  content: string
  strm_url: string | null
  decoded_url: string | null
  route_tag: string
  configured_prefix: string
  prefix_ok: boolean
  planned_url: string | null
  sync_state: string
  siblings: Array<{
    name: string
    rel_path: string
    kind: string
    size: number | null
    previewable: boolean
    is_current: boolean
  }>
}

export async function fetchStrmDirectoryPreview(
  params?: {
    dir_path?: string
    view?: 'disk' | 'planned'
    q?: string
    limit?: number
    accounts_only?: boolean
  },
  signal?: AbortSignal,
) {
  const { data } = await http.get<StrmDirectoryPreviewResult>('/dl302/strm/preview', {
    signal,
    params: {
      dir_path: params?.dir_path || '',
      view: params?.view || 'disk',
      q: params?.q || '',
      limit: params?.limit || 100,
      accounts_only: Boolean(params?.accounts_only),
    },
  })
  return data
}

export async function fetchStrmFilePreview(relPath: string) {
  const { data } = await http.get<StrmFilePreviewResult>('/dl302/strm/file-preview', {
    params: { rel_path: relPath },
  })
  return data
}

export interface StrmMigrateDirEntry {
  path: string
  name: string
  writable: boolean
  has_strm_hint: boolean
  has_nfo_hint: boolean
  is_strm_root?: boolean
}

export interface StrmMigrateBrowseDirsResult {
  ok: boolean
  current_path: string
  parent_path: string
  writable: boolean
  strm_root_dir: string
  entries: StrmMigrateDirEntry[]
}

export interface StrmPlatformMigratePayload {
  mode: 'rewrite_strm' | 'import_metadata'
  source_dir?: string | null
  target_dir?: string | null
  account_ids?: number[] | null
  strip_prefix?: string | null
  prepend_prefix?: string | null
  only_matched_strm_dirs?: boolean
  overwrite_existing?: boolean
  transfer_mode?: 'auto' | 'copy'
  backup?: boolean
  auto_queue_missing_nfo?: boolean
  prune_orphan_strm?: boolean
}

export interface StrmPlatformMigrateUnmatchedPrefixItem {
  prefix: string
  count: number
  sample_dir: string
}

export interface StrmPlatformMigrateUnmatchedDirSample {
  source_dir: string
  mapped_dir: string
  sample_file: string
}

export interface StrmPlatformMigratePreviewResult {
  ok: boolean
  mode: 'rewrite_strm' | 'import_metadata'
  source_dir?: string
  target_dir: string
  writable: boolean
  same_filesystem?: boolean
  effective_action?: 'hardlink' | 'copy'
  tmdb_configured?: boolean
  tmdb_backfill_eligible?: boolean
  tmdb_backfill_dir_prefix?: string
  orphan_prune_allowed?: boolean
  orphan_prune_guard_reason?: string
  warning: string
  cache_media_total?: number
  target_strm_dir_count?: number
  alignment: {
    strip_prefix: string
    prepend_prefix: string
    match_field?: string
  }
  detected_sources?: Array<{ key: string; label: string; count: number }>
  hit_rate_percent?: number
  embed_fid_anchor?: boolean
  prefix_url?: string
  counts: Record<string, number>
  samples: Array<Record<string, any>>
  unmatched_samples?: Array<{ path: string; reason: string; old_url: string }>
  unmatched_top_prefixes?: StrmPlatformMigrateUnmatchedPrefixItem[]
  unmatched_dir_samples?: StrmPlatformMigrateUnmatchedDirSample[]
  missing_nfo_samples?: string[]
  orphan_samples?: string[]
  message: string
}

export interface StrmPlatformMigratePreviewJob {
  job_id: string
  mode: 'rewrite_strm' | 'import_metadata'
  status: 'queued' | 'running' | 'completed' | 'cancelled' | 'failed' | string
  stage: 'queued' | 'scanning_target' | 'scanning_source' | 'analyzing' | 'completed' | 'cancelled' | 'failed' | string
  stage_index: number
  stage_total: number
  percent: number
  finished: boolean
  cancelled: boolean
  cancel_requested: boolean
  scanned_target_dirs: number
  scanned_target_strm: number
  scanned_source_dirs: number
  scanned_source_files: number
  elapsed_sec?: number
  message: string
  error?: string | null
  result?: StrmPlatformMigratePreviewResult | null
  params?: {
    mode?: 'rewrite_strm' | 'import_metadata'
    source_dir?: string
    target_dir?: string
    account_ids?: number[]
    strip_prefix?: string
    prepend_prefix?: string
    only_matched_strm_dirs?: boolean
    overwrite_existing?: boolean
    transfer_mode?: 'auto' | 'copy'
    auto_queue_missing_nfo?: boolean
    prune_orphan_strm?: boolean
  }
  created_at?: string
  updated_at?: string
}

export interface StrmPlatformMigrateActivePreviewResult {
  ok: boolean
  job: StrmPlatformMigratePreviewJob | null
  latest_by_mode?: {
    rewrite_strm?: StrmPlatformMigratePreviewJob | null
    import_metadata?: StrmPlatformMigratePreviewJob | null
  }
}

export interface StrmPlatformMigrateJob {
  job_id: string
  mode: 'rewrite_strm' | 'import_metadata'
  source_dir: string
  target_dir: string
  status: 'queued' | 'running' | 'completed' | 'paused' | 'failed' | string
  stage: string
  finished: boolean
  paused: boolean
  cancel_requested: boolean
  done: number
  total: number
  percent: number
  rewritten: number
  already_migrated: number
  copied: number
  hardlinked: number
  skipped: number
  skipped_existing?: number
  skipped_unmatched_dir?: number
  show_parent_matched_count?: number
  companion_subdir_matched_count?: number
  unmatched_top_prefixes?: StrmPlatformMigrateUnmatchedPrefixItem[]
  ambiguous: number
  unmatched: number
  failed: number
  bytes_transferred: number
  pruned_orphans?: number
  pruned_sidecars?: number
  pruned_dirs?: number
  missing_nfo_dirs?: number
  tmdb_backfill_queued?: boolean
  tmdb_backfill_job_id?: string | null
  tmdb_backfill_message?: string
  backup_filename?: string | null
  elapsed_sec?: number
  rate_per_sec?: number
  eta_seconds?: number | null
  message: string
  error?: string | null
  created_at?: string
  updated_at?: string
}

export interface StrmPlatformMigrateBackupItem {
  backup_filename: string
  size_bytes: number
  created_at: string
  target_dir: string
  file_count: number
}

export interface StrmPlatformMigrateActiveResult {
  ok: boolean
  job: StrmPlatformMigrateJob | null
  backups: StrmPlatformMigrateBackupItem[]
}

export async function browseStrmMigrateDirs(path?: string) {
  const { data } = await http.get<StrmMigrateBrowseDirsResult>('/dl302/strm/migrate/browse-dirs', {
    params: path ? { path } : {},
  })
  return data
}

export async function previewStrmPlatformMigrate(payload: StrmPlatformMigratePayload) {
  const { data } = await http.post<StrmPlatformMigratePreviewResult>('/dl302/strm/migrate/preview', payload, {
    timeout: 120000,
  })
  return data
}

export async function submitStrmPlatformMigratePreviewJob(payload: StrmPlatformMigratePayload) {
  const { data } = await http.post<{
    ok: boolean
    reused?: boolean
    job_id: string
    job: StrmPlatformMigratePreviewJob
    message: string
  }>('/dl302/strm/migrate/preview/jobs', payload)
  return data
}

export async function fetchActiveStrmPlatformMigratePreviewJob(
  mode?: 'rewrite_strm' | 'import_metadata',
  signal?: AbortSignal,
) {
  const { data } = await http.get<StrmPlatformMigrateActivePreviewResult>('/dl302/strm/migrate/preview/jobs/active', {
    params: mode ? { mode } : {},
    signal,
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export async function fetchStrmPlatformMigratePreviewJob(jobId: string, signal?: AbortSignal) {
  const { data } = await http.get<{ ok: boolean; job: StrmPlatformMigratePreviewJob }>(
    `/dl302/strm/migrate/preview/jobs/${encodeURIComponent(jobId)}`,
    {
      signal,
      headers: { 'X-Silent-Toast': '1' },
    },
  )
  return data
}

export async function cancelStrmPlatformMigratePreviewJob(jobId: string) {
  const { data } = await http.post<{ ok: boolean; job: StrmPlatformMigratePreviewJob; message: string }>(
    `/dl302/strm/migrate/preview/jobs/${encodeURIComponent(jobId)}/cancel`,
  )
  return data
}

export async function submitStrmPlatformMigrateJob(payload: StrmPlatformMigratePayload) {
  const { data } = await http.post<{ ok: boolean; reused?: boolean; job_id: string; job: StrmPlatformMigrateJob; message: string }>(
    '/dl302/strm/migrate/jobs',
    payload,
  )
  return data
}

export async function fetchActiveStrmPlatformMigrateJob(signal?: AbortSignal) {
  const { data } = await http.get<StrmPlatformMigrateActiveResult>('/dl302/strm/migrate/jobs/active', {
    signal,
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export async function pauseStrmPlatformMigrateJob(jobId: string) {
  const { data } = await http.post<{ ok: boolean; job: StrmPlatformMigrateJob; message: string }>(
    `/dl302/strm/migrate/jobs/${jobId}/pause`,
  )
  return data
}

export async function rollbackStrmPlatformMigrate(payload: { backup_filename: string; target_dir?: string | null }) {
  const { data } = await http.post<{ ok: boolean; backup_filename: string; target_dir: string; restored: number; skipped: number; message: string }>(
    '/dl302/strm/migrate/rollback',
    payload,
    { timeout: 120000 },
  )
  return data
}

// ---------------- v2.55.0: 全栈「删源即时联动」状态与一键配置 ----------------
export interface StrmDeleteSync115AccountItem {
  account_id: number
  name: string
  has_cookie: boolean
  life_realtime_enabled: boolean
  life_realtime_interval_seconds: number
  life_delete_sync_strm: boolean
  daemon_watched: boolean
  ready: boolean
  last_removed_strm_count: number
  last_updated_at?: string | null
}

export interface StrmDeleteSyncStatus {
  ok: boolean
  strm_enabled: boolean
  strm_mode: string
  strm_auto_refresh_media: boolean
  media_servers_enabled_count: number
  media_server_names: string[]
  file_manager_instant_sync: boolean
  daemon_running: boolean
  cloud115_total: number
  cloud115_ready: number
  cloud115_accounts: StrmDeleteSync115AccountItem[]
  other_drive_accounts_count: number
  overall_ready: 'full' | 'partial' | 'off' | string
  capability_note: string
}

export interface StrmDeleteSyncQuickEnablePayload {
  enable_115_realtime?: boolean
  enable_115_delete_sync?: boolean
  interval_seconds?: number
  enable_auto_refresh_media?: boolean
  account_ids?: number[] | null
}

export async function fetchStrmDeleteSyncStatus() {
  const { data } = await http.get<StrmDeleteSyncStatus>('/dl302/strm/delete-sync/status', {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export async function quickEnableStrmDeleteSync(payload: StrmDeleteSyncQuickEnablePayload) {
  const { data } = await http.post<{
    ok: boolean
    updated_accounts: string[]
    skipped_no_cookie: string[]
    message: string
    status: StrmDeleteSyncStatus
  }>('/dl302/strm/delete-sync/quick-enable', payload)
  return data
}

// ---------------- v3.3.0 Stage 2: 一站式「多账号分流与防风控」工作台 ----------------

export interface RoutingWorkbenchGlobalPolicy {
  route_strategy: 'priority' | 'weighted_rr' | 'smart' | 'sticky_ip' | 'least_used'
  prefer_cached_account: boolean
  sticky_scope: 'auto' | 'device_id' | 'client_ip' | 'client_ip_path'
  default_master_policy: 'master_active' | 'master_fallback_only' | 'master_storage_only'
  trusted_proxy_cidrs: string[]
  entry_rate_limit_mode: 'off' | 'observe' | 'enforce'
  entry_cold_rpm: number
  entry_hot_rpm: number
  entry_proxy_concurrency: number
  entry_metadata_rpm: number
  strict_lease_max_ips: number
  strict_lease_hold_sec: number
  playback_write_max_per_min: number
  playback_write_max_per_hour: number
  dl2_jit_timeout_sec?: number
  cross_drive_offload_mode?: 'off' | 'wan_only' | 'always'
  replica_disk_trigger_pct?: number
  replica_hot_play_threshold?: number
  strict_lease_proxy_fallback?: boolean
  peer_sub_relay_enabled?: boolean
  cloud115_daily_share_limit?: number
}

export interface RoutingActiveLeaseItem {
  client_ip: string
  viewer_key?: string
  drive_key: string
  state: string
  lease_hold_until: string
  expires_in_sec: number
}

export interface RoutingCooldownLeaseItem {
  client_ip: string
  subnet: string
  drive_key: string
  state: string
  cooldown_until: string
  cooldown_remaining_sec: number
}

export interface RoutingWorkbenchAccountRow {
  runtime_source?: RoutingAuthoritySource | 'legacy'
  share_recently_restricted?: boolean
  share_restricted_until_unix?: number
  dl2_throttled?: boolean
  dl2_throttle_detail?: string
  dl2_daily_streamed_bytes?: number
  capacity_unknown?: boolean
  dl2_in_cooldown?: boolean
  dl2_cooldown_remaining_s?: number
  dl2_quota_exhausted?: boolean
  dl2_vip_limited?: boolean
  dl2_last_error?: string
  dl2_daily_redirects?: number
  share_restricted?: boolean
  share_restricted_reason?: string
  share_cooldown_remaining_sec?: number
  risk_frozen?: boolean
  risk_freeze_remaining_sec?: number
  ip_history_count?: number
  ip_history_remaining_sec?: number
  id: number
  name: string
  drive_type: string
  enabled: boolean
  priority: number
  account_role: 'standalone' | 'master' | 'sub_player' | 'cas_backup'
  master_account_id: number | null
  master_account_ids?: number[]
  master_playback_policy: 'inherit' | 'master_active' | 'master_fallback_only' | 'master_storage_only'
  effective_master_policy: 'master_active' | 'master_fallback_only' | 'master_storage_only'
  dl2_weight: number
  dl2_max_qps: number | null
  dl2_daily_redirect_limit: number | null
  active_strict_leases: number
  active_leases?: RoutingActiveLeaseItem[]
  recent_viewer_ips?: Array<{ client_ip: string; request_count: number; last_seen_at: string; seconds_ago: number }>
  recent_viewer_ip_count?: number
  cooldown_leases_count?: number
  cooldown_leases?: RoutingCooldownLeaseItem[]
  can_master_storage_only?: boolean
  supports_cas_backup?: boolean
  supports_multi_role?: boolean
  has_same_drive_peers: boolean
  capacity_warning_threshold?: number
  strict_lease_max_ips?: number | null
  ip_switch_cooldown_sec?: number
  account_group?: string
  proxy_url_masked?: string
  scan_rps?: number | null
  scan_concurrency?: number | null
  offload_mode?: SavedOffloadMode
  replica_cache_dir?: string
  replica_quota_gb?: number
  seed_max_file_size_gb?: number | null
  seed_min_free_gb?: number | null
  daily_share_limit?: number | null
  daily_share_used?: number | null
  effective_daily_share_limit?: number | null
  always_proxy?: boolean
}

export interface RoutingWorkbenchState extends RoutingWorkbenchV2 {
  routing_revision: string
  global_policy: RoutingWorkbenchGlobalPolicy
  accounts: RoutingWorkbenchAccountRow[]
  has_multi_account_drive: boolean
  has_custom_routing: boolean
  strict_lease_total: number
  write_budget_snapshot: {
    max_per_minute: number
    max_per_hour: number
    accounts: Record<
      string,
      {
        account_name?: string
        drive_type?: string
        last_minute_attempts?: number | null
        last_hour_attempts?: number | null
        write_attempts_total: number
        replicas_created_total?: number | null
        rejected_total?: number | null
      }
    >
  }
}

export interface RoutingAccountPatchPayload {
  account_id: number
  priority?: number
  capacity_warning_threshold?: number
  dl2_weight?: number
  dl2_max_qps?: number | null
  dl2_daily_redirect_limit?: number | null
  master_playback_policy?: 'inherit' | 'master_active' | 'master_fallback_only' | 'master_storage_only'
  strict_lease_max_ips?: number | null
  ip_switch_cooldown_sec?: number
  account_group?: string
  proxy_url?: string
  clear_proxy?: boolean
  scan_rps?: number | null
  scan_concurrency?: number | null
  offload_mode?: RoutingOffloadMode
  replica_cache_dir?: string
  replica_quota_gb?: number
  seed_max_file_size_gb?: number | null
  seed_min_free_gb?: number | null
  daily_share_limit?: number | null
  always_proxy?: boolean
}

export async function fetchRoutingWorkbench({ reconcileSync = false, signal }: { reconcileSync?: boolean, signal?: AbortSignal } = {}) {
  const { data } = await http.get<RoutingWorkbenchState>('/dl302/routing-workbench', {
    signal,
    params: reconcileSync ? { reconcile_sync: 1 } : undefined,
  })
  return data
}

export async function patchRoutingWorkbenchPolicyV2(payload: PolicyPatch) {
  const { data } = await http.patch<RoutingWorkbenchState>('/dl302/routing-workbench', payload)
  return data
}

export async function saveRoutingWorkbench(payload: {
  expected_revision: string
  expected_policy_revision: number
  policy_v2?: RoutingPolicyV2
  global_policy?: Partial<RoutingWorkbenchGlobalPolicy>
  account_updates?: RoutingAccountPatchPayload[]
}) {
  const { data } = await http.put<RoutingWorkbenchState & { updated_account_ids?: number[] }>(
    '/dl302/routing-workbench',
    payload,
    // The workbench explains conflicts and keeps the draft available for review.
    { headers: { 'X-Silent-Toast': '1' } },
  )
  return data
}

export async function updateRoutingAccountRole(payload: {
  account_id: number
  account_role: 'standalone' | 'master' | 'sub_player' | 'cas_backup'
  master_account_id?: number | null
  master_account_ids?: number[]
  master_playback_policy?: 'inherit' | 'master_active' | 'master_fallback_only' | 'master_storage_only'
  expected_revision: string
  expected_policy_revision: number
}) {
  const { data } = await http.post<
    RoutingWorkbenchState & {
      updated_account_id?: number
      auto_promoted_master_id?: number
      auto_promoted_master_name?: string
      auto_promoted_master_ids?: number[]
      auto_promoted_master_names?: string[]
      auto_demoted_master_ids?: number[]
      auto_demoted_master_names?: string[]
    }
  >('/dl302/routing-workbench/account-role', payload)
  return data
}

export interface RoutingAutoAssignResponse extends RoutingWorkbenchState {
  assigned_groups: Array<{
    drive_type: string
    master_id: number
    master_name: string
    sub_ids: number[]
    sub_names: string[]
  }>
  assigned_sub_count: number
}

export async function autoAssignRoutingRoles(expectedRevision: string, expectedPolicyRevision: number) {
  const { data } = await http.post<RoutingAutoAssignResponse>('/dl302/routing-workbench/auto-assign-roles', {
    expected_revision: expectedRevision,
    expected_policy_revision: expectedPolicyRevision,
  })
  return data
}

interface CleanupAccount {
  drive_type: string
  account_id: number
  account_name: string
  freed_bytes: number
}

export interface ReplicaCleanupItem extends CleanupAccount {
  ts: string
  title: string
  path: string
  reason: string
  trigger_pct: number
}

export interface ReplicaCleanupHistory {
  items: ReplicaCleanupItem[]
  runs: Array<{ ts: string; evicted_count: number; freed_bytes: number; trigger_pct?: number }>
  by_account: Array<CleanupAccount & { evicted_count: number }>
  total_items: number
  total_freed_bytes: number
}

export async function fetchRoutingReplicaCleanupHistory(
  params: { limit?: number; drive_type?: string; account_id?: number } = {}, signal?: AbortSignal,
) {
  const { data } = await http.get<ReplicaCleanupHistory>('/dl302/routing-workbench/replica-cleanup/history', {
    params, signal, headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export interface RoutingReplicaCleanupResult extends Pick<ReplicaCleanupHistory, 'items' | 'by_account'> {
  skipped?: string
  ok: boolean
  evicted_count: number
  freed_bytes: number
  skipped_protected: number
  skipped_hot: number
  skipped_blocked: number
  disk_triggered_accounts: number
  trigger_pct?: number
  hot_play_threshold?: number
}

export async function triggerRoutingReplicaCleanup() {
  const { data } = await http.post<RoutingReplicaCleanupResult>('/dl302/routing-workbench/replica-cleanup')
  return data
}

export interface RoutingReleaseLeasesResult {
  ok: boolean
  account_id: number
  account_name: string
  active_strict_leases: number
  cleared_active: number
  cleared_cooldown: number
  cleared_total: number
}

export async function releaseRoutingAccountLeases(accountId: number) {
  const { data } = await http.post<RoutingReleaseLeasesResult>(
    `/dl302/routing-workbench/accounts/${accountId}/release-leases`,
  )
  return data
}

export interface RoutingSimulateItemResult {
  client_ip: string
  network_zone: 'intranet' | 'wan' | string
  decision: 'redirect_302' | 'cross_drive_offload' | 'proxy_always' | 'proxy_fallback' | 'blocked_503' | string
  selected_account_id: number | null
  selected_account_name: string | null
  selected_drive_type: string | null
  selected_role: string | null
  pool_tier: string
  reason_steps: string[]
}

export interface RoutingSimulateResult {
  ok: boolean
  drive_type: string
  route_strategy: string
  cross_drive_offload_mode: string
  strict_lease_max_ips: number
  strict_lease_proxy_fallback: boolean
  sample_path: string
  sample_path_lsdir_matches: number
  sample_path_replica_matches: number
  simulated_at: string
  results: RoutingSimulateItemResult[]
}

export async function simulateRoutingWorkbench(payload: {
  drive_type: string
  client_ips: string[]
  is_intranet?: boolean | null
  sample_path?: string
  policy_v2?: RoutingPolicyV2
  draft_global_policy?: Partial<RoutingWorkbenchGlobalPolicy>
  draft_accounts?: RoutingAccountPatchPayload[]
}) {
  const { data } = await http.post<RoutingSimulateResult>('/dl302/routing-workbench/simulate', payload, {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export interface ReplicaJob {
  last_error?: string | null
  reason?: string | null
  id: number
  priority: string
  job_type: string
  state: string
  attempts: number
  drive_type: string
  source_account_name: string
  target_account_name: string
  file_name: string
  rel_path: string
  source_fid: string
  updated_at: string
}

export interface ReplicaJobsPage {
  items: ReplicaJob[]
  summary: Record<string, number>
  page: number
  page_size: number
  total: number
}

export interface DriveSuggestion {
  id: string
  title: string
  reason: string
  can_apply: boolean
  severity: 'high' | 'medium' | 'info'
}

export interface DriveTuningReport {
  revision: number
  routing_revision?: string
  hours: number
  truncated: boolean
  drives: Array<{
    drive_type: string
    total_requests: number
    sample_sufficient: boolean
    link_delivery_rate: number | null
    confirmed_playback_rate: number | null
    unknown_rate: number | null
    policy_reject_rate: number | null
    upstream_error_rate: number | null
    timeout_rate: number | null
    avg_resolve_ms: number | null
    p95_resolve_ms: number | null
    suggestions: DriveSuggestion[]
  }>
}

const jobsPath = '/dl302/routing-workbench/replica-jobs'
const tuningPath = '/dl302/routing-workbench/drive-tuning'

export async function fetchReplicaJobs(params: { page: number, priority?: string, state?: string }, signal: AbortSignal) {
  return (await http.get<ReplicaJobsPage>(jobsPath, { params, signal })).data
}

export async function changeReplicaJob(action: 'retry' | 'cancel' | 'run-once', signal: AbortSignal, id?: number) {
  const path = id == null ? jobsPath : jobsPath + '/' + id
  return (await http.post(path + '/' + action, null, { signal })).data
}

export async function fetchDriveTuning(hours: number, signal: AbortSignal) {
  const { data } = await http.get<DriveTuningReport>(tuningPath, { params: { hours }, signal })
  if (data.routing_revision || !data.drives.some(drive => drive.suggestions.some(item => item.can_apply))) return data
  const snapshot = await fetchRoutingWorkbench({ signal })
  if (snapshot.saved_revision !== data.revision || !snapshot.routing_revision) throw new Error('配置已更新，请刷新分析')
  return { ...data, routing_revision: snapshot.routing_revision }
}

export async function applyDriveTuningSuggestion(
  suggestion_id: string, expected_revision: number, signal: AbortSignal, expected_routing_revision?: string,
) {
  return (await http.post<{ tuning: DriveTuningReport, workbench: RoutingWorkbenchState }>(
    tuningPath + '/apply', { suggestion_id, expected_revision, expected_routing_revision }, { signal },
  )).data
}

// ---------------- v3.5.0-beta.4: CAS 2.0 容灾拓扑与定时/自定义副本瘦身 ----------------
export interface CasReplicaGcAccountPolicy {
  enabled?: boolean
  cold_unplayed_days?: number
  max_cas_space_gb?: number
  max_drive_usage_pct?: number
  protect_recent_play_hours?: number
  protect_hot_play_7d_min_count?: number
}

export interface CasReplicaGcConfig {
  enabled: boolean
  schedule_interval_hours: number
  cold_unplayed_days: number
  max_cas_space_gb: number
  max_drive_usage_pct: number
  protect_recent_play_hours: number
  protect_hot_play_7d_min_count: number
  per_account_policies: Record<string, CasReplicaGcAccountPolicy>
}

export interface CasTopologySummary {
  total_manifests: number
  active_multi_source_count: number
  single_source_count: number
  dormant_resurrectable_count: number
  total_managed_replicas: number
  total_managed_bytes: number
  legacy_casx_replicas: number
  legacy_casx_bytes: number
}

export interface CasTopologyNode {
  account_id: number
  account_name: string
  drive_type: string
  enabled: boolean
  account_role: string
  supports_rapid_upload: boolean
  safe_trash_supported: boolean
  blocked_delete_reason: string
  cas_replica_count: number
  cas_bytes: number
  legacy_casx_count: number
  legacy_casx_bytes: number
  drive_used_bytes: number | null
  drive_total_bytes: number | null
  drive_usage_pct: number | null
  cold_reclaimable_count: number
  cold_reclaimable_bytes: number
  pending_release_bytes?: number
  effective_gc_policy: {
    enabled: boolean
    cold_unplayed_days: number
    max_cas_space_gb: number
    max_drive_usage_pct: number
    protect_recent_play_hours: number
    protect_hot_play_7d_min_count: number
  }
}

export interface CasTopologyResult {
  summary: CasTopologySummary
  nodes: CasTopologyNode[]
}

export interface CasReplicaGcAccountRunRow {
  account_id: number
  candidate_count: number
  reclaimable_bytes: number
  deleted_count: number
  freed_bytes: number
  used: number | null
  total: number | null
}

export interface CasReplicaGcRunResult {
  ok: boolean
  ts: string
  trigger: string
  dry_run: boolean
  candidate_count: number
  reclaimable_bytes: number
  deleted_count: number
  freed_bytes: number
  dormant_count: number
  failed_count: number
  skipped_protected: number
  skipped_hot: number
  blocked_unsafe_drives: number
  skipped_unresurrectable: number
  skipped_unmanaged: number
  skipped_disabled: number
  skipped_lease: number
  by_account: CasReplicaGcAccountRunRow[]
  items?: Array<Record<string, unknown>>
  errors?: string[]
}

export interface CasReplicaGcHistoryResult {
  items: CasReplicaGcRunResult[]
  total: number
}

export async function fetchCasTopology(signal?: AbortSignal) {
  const { data } = await http.get<CasTopologyResult>('/dl302/cas/topology', {
    signal,
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export async function fetchCasReplicaGcConfig(signal?: AbortSignal) {
  const { data } = await http.get<CasReplicaGcConfig>('/dl302/cas/replica-gc/config', {
    signal,
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export async function saveCasReplicaGcConfig(payload: Partial<CasReplicaGcConfig>) {
  const { data } = await http.put<CasReplicaGcConfig>('/dl302/cas/replica-gc/config', payload)
  return data
}

export async function runCasReplicaGc(payload: {
  dry_run: boolean
  target_account_ids?: number[] | null
  override_cold_days?: number | null
  limit?: number
}) {
  const { data } = await http.post<CasReplicaGcRunResult>('/dl302/cas/replica-gc/run', payload, {
    timeout: 120000,
  })
  return data
}

export async function fetchCasReplicaGcHistory(limit = 20, signal?: AbortSignal) {
  const { data } = await http.get<CasReplicaGcHistoryResult>('/dl302/cas/replica-gc/history', {
    params: { limit },
    signal,
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

// ---------------- v3.5.0-beta.4: STRM 疑似幽灵死链复核与安全清理 ----------------
export interface StrmGhostDeadlinkEntry {
  entry_key: string
  drive_key: string
  rel_path: string
  status: 'confirmed_dead' | 'observing' | string
  strike_count: number
  first_404_at: number
  last_404_at: number
  last_seen_at: number
  strm_rel_path?: string | null
  owned_by_cloudautostrm?: boolean
  review_status?: string
}

export interface StrmGhostDeadlinksResult {
  confirmed_count: number
  observing_count: number
  cleanable_owned_count: number
  entries: StrmGhostDeadlinkEntry[]
}

export interface StrmGhostDeadlinkCleanupResult {
  ok?: boolean
  reason?: string
  dry_run: boolean
  deleted_count: number
  cleanable_count: number
  blocked_count: number
  entries: Array<{ entry_key: string; status: string }>
}

export async function fetchStrmGhostDeadlinks(includeObserving = false, signal?: AbortSignal) {
  const { data } = await http.get<StrmGhostDeadlinksResult>('/dl302/strm/ghost-deadlinks', {
    params: { include_observing: includeObserving },
    signal,
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export async function cleanupStrmGhostDeadlinks(payload: {
  dry_run: boolean
  entry_keys?: string[] | null
}) {
  const { data } = await http.post<StrmGhostDeadlinkCleanupResult>('/dl302/strm/ghost-deadlinks/cleanup', payload)
  return data
}

export async function dismissStrmGhostDeadlinks(entryKeys: string[]) {
  const { data } = await http.post<{ dismissed_count: number }>('/dl302/strm/ghost-deadlinks/dismiss', {
    entry_keys: entryKeys,
  })
  return data
}

// ---------------- 个人基础运行环境与可信反代（标准版 / Pro 共用） ----------------
export interface BasicDeploymentState {
  environment: 'home_nas' | 'cloud_vps' | 'cloud_vps_proxy'
  verified_home_egress: boolean
  trusted_proxy_cidrs: string[]
  lan_bandwidth_exempt?: boolean
  lan_exempt_cidrs?: string[]
  proxy: {
    enabled_drives: string[]
    max_streams: number
    max_mbps: number
    lan_bandwidth_exempt?: boolean
  }
  saved_revision: number
  applied_go_revision: number
  go_snapshot_synced: boolean
  proxy_detection: {
    egress_trust: string
    suggested_cidr: string
    requires_confirmation: boolean
    source?: string
    playback_suggested_cidrs?: string[]
    detected_proxies?: DetectedProxyItem[]
  }
}

export interface BasicDeploymentUpdatePayload {
  environment: 'home_nas' | 'cloud_vps' | 'cloud_vps_proxy'
  verified_home_egress?: boolean
  trusted_proxy_cidrs?: string[]
  lan_bandwidth_exempt?: boolean
  lan_exempt_cidrs?: string[]
  proxy_enabled_drives?: string[]
  proxy_max_streams?: number
  proxy_max_mbps?: number
}

export async function getBasicDeployment(signal?: AbortSignal) {
  const { data } = await http.get<BasicDeploymentState>('/dl302/basic-deployment', {
    signal,
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export async function updateBasicDeployment(payload: BasicDeploymentUpdatePayload) {
  const { data } = await http.put<BasicDeploymentState>('/dl302/basic-deployment', payload)
  return data
}
