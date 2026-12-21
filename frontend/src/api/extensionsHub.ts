import { http } from '@/api/http'

const SILENT = { headers: { 'X-Silent-Toast': '1' } }

export type PlaybackRecord = {
  id: number
  route: string
  proxy_mode: string
  file_path: string | null
  media_title: string | null
  client_ip?: string | null
  user_agent?: string | null
  cache_hit: boolean
  seed_source_drive: string | null
  seed_source_account: string | null
  status_code: number
  auth_ms?: number
  rate_limit_ms?: number
  output_ms?: number
  total_ms: number
  resolve_ms: number
  link_ms: number
  stream_ms?: number
  ttfb_ms?: number
  resolve_ok?: boolean
  resolve_reason?: string | null
  is_seeded?: boolean
  seed_source_label?: string | null
  error_stage: string | null
  error_reason: string | null
  created_at: string
}

export type PlaybackSeedingTargetItem = {
  account_name: string
  drive: string
  total: number
  success: number
  failed: number
  ratio: number
  last_at: string
}

export type PlaybackSeedingSourceItem = {
  source_name: string
  drive: string
  total: number
  success: number
  failed: number
  ratio: number
  last_at: string
}

export type PlaybackActiveLeaseItem = {
  account_id: number
  account_name: string
  drive_type: string
  active_ips: number
  max_ips: number
}

export type PlaybackWriteBudgetSnapshot = {
  max_per_minute: number
  max_per_hour: number
  accounts: Record<
    string,
    {
      account_name?: string
      drive_type?: string
      last_minute_attempts: number
      last_hour_attempts: number
      write_attempts_total: number
      replicas_created_total: number
      rejected_total: number
    }
  >
}

export type PlaybackSeedingDashboard = {
  hours: number
  summary: {
    total: number
    success: number
    failed: number
    seeded_accounts_count: number
  }
  by_target: PlaybackSeedingTargetItem[]
  by_source: PlaybackSeedingSourceItem[]
  active_leases: PlaybackActiveLeaseItem[]
  bound_accounts_count: number
  total_active_ips: number
  write_budget_snapshot?: PlaybackWriteBudgetSnapshot | null
}

export type PlaybackTrendPoint = {
  bucket: string
  total: number
  cache_hits: number
  errors: number
  avg_total_ms: number
}

export type PlaybackHotItem = {
  title: string
  file_path: string | null
  plays: number
  cache_hits: number
  avg_ms: number
  last_played_at: string | null
}

export type PlaybackStats = {
  hours: number
  total: number
  cache_hits: number
  cache_hit_rate: number
  errors: number
  avg_ms: Record<string, number>
  by_drive: Record<string, number>
  by_error_stage: Record<string, number>
  by_client?: Record<string, number>
  by_route?: Record<string, number>
  trend_granularity?: 'hour' | 'day' | string
  trend?: PlaybackTrendPoint[]
  hot_items?: PlaybackHotItem[]
}

export type DoubanSub = {
  id: number
  name: string
  main_category: string
  sub_category: string
  top_n: number
  min_rating: number
  enabled: boolean
  auto_create_task?: boolean
  last_synced_at: string | null
  last_error: string | null
}

export type MoviePilotSub = {
  id: number
  mp_sub_id: string | null
  title: string
  media_type: string
  tmdb_id: number | null
  year: number | null
  season: number | null
  state: string
  linked_task_id: number | null
  last_synced_at: string | null
}

export type HDHiveAccount = {
  id: number
  name: string
  base_url: string
  role: string
  points: number
  auto_unlock_max_points: number
  checkin_enabled: boolean
  enabled: boolean
  last_checkin_at: string | null
  last_checkin_result: string | null
}

export type SubreqItem = {
  id: number
  channel: string
  external_username: string | null
  media_type: string
  tmdb_id: number | null
  title: string
  year: number | null
  season: number | null
  status: string
  auto_approved: boolean
  requested_account?: string | null
  decided_at?: string | null
  reject_reason: string | null
  linked_task_id: number | null
  created_at: string
}

export type SubreqChannel = {
  id: number
  channel: string
  enabled: boolean
  auto_approve: boolean
  default_account: string | null
  config_json?: string | null
  last_active_at?: string | null
  updated_at?: string | null
}

export type SubreqSettings = {
  enabled: boolean
}

export async function fetchPlaybackRecords(options: boolean | { onlyErrors?: boolean; page?: number; pageSize?: number } = false) {
  const opts = typeof options === 'boolean' ? { onlyErrors: options } : options || {}
  const page = Math.max(1, Number(opts.page || 1))
  const pageSize = Math.max(1, Math.min(200, Number(opts.pageSize || 50)))
  const { data } = await http.get<{ total: number; page: number; page_size: number; items: PlaybackRecord[] }>('/playback/records', {
    params: { only_errors: Boolean(opts.onlyErrors), page, page_size: pageSize },
  })
  return data
}

export async function purgePlaybackRecords(retentionDays = 30) {
  const { data } = await http.delete<{ ok: boolean; deleted: number }>('/playback/records/purge', {
    params: { retention_days: retentionDays },
  })
  return data
}

export async function fetchPlaybackStats(hours = 24, topN = 10) {
  const { data } = await http.get<PlaybackStats>('/playback/stats', { params: { hours, top_n: topN } })
  return data
}

export async function fetchSeedingDashboard(hours = 720) {
  const { data } = await http.get<PlaybackSeedingDashboard>('/playback/seeding-dashboard', { params: { hours } })
  return data
}

export async function triggerPlaybackLogIngest() {
  const { data } = await http.post<{ ok: boolean; ingested: number; skipped: number; exists?: boolean }>('/playback/ingest', {}, SILENT)
  return data
}

export async function fetchDoubanSubs() {
  const { data } = await http.get<DoubanSub[]>('/subscriptions/douban')
  return data
}

export async function createDoubanSub(payload: {
  name: string
  main_category: string
  sub_category: string
  top_n: number
  min_rating: number
  auto_create_task?: boolean
}) {
  const { data } = await http.post<DoubanSub>('/subscriptions/douban', payload, SILENT)
  return data
}

export type DoubanSubItem = {
  id: number
  subscription_id: number
  douban_id: string
  title: string
  year: number | null
  rating: number | null
  media_type: string | null
  tmdb_id: number | null
  poster_url: string | null
  status: string
  linked_task_id: number | null
  created_at: string
}

export async function updateDoubanSub(
  id: number,
  payload: Partial<{
    name: string
    main_category: string
    sub_category: string
    top_n: number
    min_rating: number
    enabled: boolean
    auto_create_task: boolean
  }>,
) {
  const { data } = await http.patch<DoubanSub>(`/subscriptions/douban/${id}`, payload, SILENT)
  return data
}

export async function fetchDoubanSubItems(id: number) {
  const { data } = await http.get<DoubanSubItem[]>(`/subscriptions/douban/${id}/items`)
  return data
}

export async function createTaskFromDoubanItem(itemId: number, payload?: { shareurl?: string; savepath?: string; account_name?: string }) {
  const { data } = await http.post<{ ok: boolean; task_id: number | null; message: string }>(
    `/subscriptions/douban/items/${itemId}/create-task`,
    payload || {},
    SILENT,
  )
  return data
}

export async function syncDoubanSub(id: number) {
  const { data } = await http.post<{ ok: boolean; message: string }>(`/subscriptions/douban/${id}/sync`, {}, SILENT)
  return data
}

export async function deleteDoubanSub(id: number) {
  const { data } = await http.delete<{ ok: boolean }>(`/subscriptions/douban/${id}`, SILENT)
  return data
}

export async function fetchMoviePilotSubs() {
  const { data } = await http.get<MoviePilotSub[]>('/subscriptions/moviepilot')
  return data
}

export async function pullMoviePilotSubs(payload: { base_url: string; api_token: string }) {
  const { data } = await http.post<{ ok: boolean; message: string }>('/subscriptions/moviepilot/pull', payload, SILENT)
  return data
}

export async function deleteMoviePilotSub(id: number) {
  const { data } = await http.delete<{ ok: boolean }>(`/subscriptions/moviepilot/${id}`, SILENT)
  return data
}

export async function createTaskFromMoviePilotSub(id: number, shareurl?: string) {
  const { data } = await http.post<{ ok: boolean; task_id: number | null; message: string }>(
    `/subscriptions/moviepilot/${id}/create-task`,
    shareurl ? { shareurl } : {},
    SILENT,
  )
  return data
}

export async function fetchHDHiveAccounts() {
  const { data } = await http.get<HDHiveAccount[]>('/hdhive/accounts')
  return data
}

export async function createHDHiveAccount(payload: {
  name: string
  base_url: string
  access_token?: string
  client_id?: string
  auto_unlock_max_points: number
  checkin_enabled: boolean
  checkin_is_gambler?: boolean
}) {
  const { data } = await http.post<HDHiveAccount>('/hdhive/accounts', payload, SILENT)
  return data
}

export async function checkinHDHiveAccount(id: number) {
  const { data } = await http.post<{ ok: boolean; message: string }>(`/hdhive/accounts/${id}/checkin`, {}, SILENT)
  return data
}

export async function deleteHDHiveAccount(id: number) {
  const { data } = await http.delete<{ ok: boolean }>(`/hdhive/accounts/${id}`, SILENT)
  return data
}

export async function fetchSubreqSettings() {
  const { data } = await http.get<SubreqSettings>('/subreq/settings')
  return data
}

export async function updateSubreqSettings(payload: { enabled?: boolean }) {
  const { data } = await http.put<SubreqSettings>('/subreq/settings', payload, SILENT)
  return data
}

export async function fetchSubreqRequests(status?: string, channel?: string, page = 1, pageSize = 50) {
  const { data } = await http.get<{ total: number; page?: number; page_size?: number; items: SubreqItem[] }>('/subreq/requests', {
    params: { status: status || undefined, channel: channel || undefined, page, page_size: pageSize },
  })
  return data
}

export async function createSubreq(payload: {
  channel?: string
  title: string
  media_type?: 'movie' | 'tv'
  year?: number | null
  season?: number | null
  tmdb_id?: number | null
  requested_account?: string | null
  shareurl?: string | null
  savepath?: string | null
}) {
  const { data } = await http.post<SubreqItem>('/subreq/requests', payload, SILENT)
  return data
}

export async function fetchSubreqChannels() {
  const { data } = await http.get<SubreqChannel[]>('/subreq/channels')
  return data
}

export async function updateSubreqChannel(
  channel: string,
  payload: {
    enabled?: boolean
    auto_approve?: boolean
    default_account?: string | null
    config?: Record<string, unknown> | null
  },
) {
  const { data } = await http.put<SubreqChannel>(`/subreq/channels/${encodeURIComponent(channel)}`, payload, SILENT)
  return data
}

export async function approveSubreq(
  id: number,
  payload?: {
    requested_account?: string | null
    shareurl?: string | null
    savepath?: string | null
    create_task?: boolean
  },
) {
  const { data } = await http.post<SubreqItem>(`/subreq/requests/${id}/approve`, payload || {}, SILENT)
  return data
}

export async function rejectSubreq(id: number, reason: string) {
  const { data } = await http.post<SubreqItem>(`/subreq/requests/${id}/reject`, { reason }, SILENT)
  return data
}

export async function deleteSubreq(id: number) {
  const { data } = await http.delete<{ ok: boolean }>(`/subreq/requests/${id}`, SILENT)
  return data
}
