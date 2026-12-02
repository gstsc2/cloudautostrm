import { http } from '@/api/http'
import type { components, paths } from '@/types/api.gen'

// T12: OpenAPI 生成类型锚定（dl302 核心路由与 Schema）
export type OpenApiDL302ConfigOut = components['schemas']['DL302ConfigOut']
export type OpenApiDL302ConfigResponse = paths['/api/dl302/config']['get']['responses'][200]['content']['application/json']
import type { DL302CASTask, DL302CASTaskItem, DL302CASTaskListResult, DL302CasGenerateResult, DL302Config, DL302StrmGenerateResult, DL302SupportedDriver, ProxyTarget } from '@/types/dl302'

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
  strm_source_priority?: 'video_first' | 'cas_first' | null
  cas_workers?: number | null
  dl2_strm_drives?: string[] | null
  dl2_route_strategy?: 'priority' | 'weighted_rr' | 'smart' | null
  dl2_prefer_cached_account?: boolean | null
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

export async function purgeDL302CasTasks(payload?: { account_id?: number; statuses?: string[] }) {
  const { data } = await http.post<DL302CasTaskPurgeResult>('/dl302/cas/tasks/purge', payload || {})
  return data
}
