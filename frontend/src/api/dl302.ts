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
  strm_auto_refresh_media?: boolean | null
  strm_source_priority?: 'video_first' | 'cas_first' | null
  cas_workers?: number | null
  dl2_strm_drives?: string[] | null
  dl2_route_strategy?: 'priority' | 'weighted_rr' | 'smart' | null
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
    strategy: 'priority' | 'weighted_rr' | 'smart' | string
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

export type DL302SidecarMirrorSample = {
  rel_path: string
  drive?: string
  size?: number
  account_name?: string
}

export type DL302SidecarMirrorResult = {
  ok: boolean
  dry_run: boolean
  queued?: boolean
  running?: boolean
  partial_failed?: boolean
  trigger: string
  candidates: number
  mirrored_files: number
  skipped_existing: number
  skipped_no_strm_dir: number
  skipped_cooldown?: number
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
  pending_dirs: number
  last_started_at?: number | null
  last_finished_at?: number | null
  last_result?: DL302SidecarMirrorResult | null
}

export async function runDL302SidecarMirror(payload?: {
  account_id?: number | null
  dry_run?: boolean
  max_files?: number
  sync?: boolean
}) {
  const { data } = await http.post<DL302SidecarMirrorResult>('/dl302/strm/mirror-sidecars', payload || {})
  return data
}

export async function fetchDL302SidecarMirrorStatus() {
  const { data } = await http.get<DL302SidecarMirrorStatus>('/dl302/strm/mirror-sidecars/status', {
    headers: { 'X-Silent-Toast': '1' },
  })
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
