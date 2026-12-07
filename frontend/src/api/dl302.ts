import { http } from '@/api/http'
import type { components, paths } from '@/types/api.gen'

// T12: OpenAPI 生成类型锚定（dl302 核心路由与 Schema）
export type OpenApiDL302ConfigOut = components['schemas']['DL302ConfigOut']
export type OpenApiDL302ConfigResponse = paths['/api/dl302/config']['get']['responses'][200]['content']['application/json']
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
  strm_mirror_sidecars?: boolean | null
  strm_sidecar_categories?: ('subtitle' | 'nfo' | 'artwork')[] | null
  strm_sidecar_max_files?: number | null
  strm_sidecar_overwrite_existing?: boolean | null
  strm_auto_refresh_media?: boolean | null
  strm_source_priority?: 'video_first' | 'cas_first' | null
  cas_workers?: number | null
  dl2_strm_drives?: string[] | null
  dl2_route_strategy?: 'priority' | 'weighted_rr' | 'smart' | 'sticky_ip' | null
  dl2_prefer_cached_account?: boolean | null
  quark_download_api?: 'auto' | 'tv' | 'web' | null
  quark_intranet_transport?: 'auto' | 'redirect' | 'proxy' | null
  quark_play_mode?: 'all_streaming' | 'wan_streaming' | 'download' | null
  quark_wan_streaming_enabled?: boolean | null
  quark_lan_default_quality?: '4k' | 'super' | 'high' | 'low' | null
  quark_wan_default_quality?: '4k' | 'super' | 'high' | 'low' | null
  quark_streaming_fallback?: 'fallback_raw' | 'strict' | null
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
  success_count: number
  error_count: number
  failover_in_count: number
  error_rate: number
  avg_resolve_ms: number | null
  health_score: number
  in_cooldown: boolean
  cooldown_remaining_s: number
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
    strategy: 'priority' | 'weighted_rr' | 'smart' | 'sticky_ip' | string
    prefer_cached_account: boolean
    accounts: Dl2RoutingAccountItem[]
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
  status: 'ready' | 'empty_cache' | 'no_scan_path' | 'unsupported_cookie' | 'refreshing' | 'refresh_failed' | string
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
