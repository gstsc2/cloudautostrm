import { http } from '@/api/http'
import type {
  ResourceSearchSourceCheckinResult,
  ResourceSearchSourceKey,
  ResourceSearchSourceListResponse,
  TaskSuggestionResponse,
  TaskSuggestionVerifyResponse,
} from '@/types/resourceSearch'

export async function fetchResourceSearchSources(signal?: AbortSignal) {
  const { data } = await http.get<ResourceSearchSourceListResponse>('/resource-search/sources', { signal })
  return data
}

export async function patchResourceSearchSource(
  key: ResourceSearchSourceKey,
  payload: Partial<{
    enabled: boolean
    checkin_enabled: boolean
    checkin_is_gambler: boolean
    drive_scopes: string[]
    reset_drive_scopes: boolean
    server: string | null
    username: string | null
    password: string | null
    token: string | null
  }>,
  signal?: AbortSignal,
) {
  const { data } = await http.patch<ResourceSearchSourceListResponse>(`/resource-search/sources/${encodeURIComponent(key)}`, payload, { signal })
  return data
}

export async function enableBuiltinSources(signal: AbortSignal, includeTelegram?: boolean) {
  let data = await fetchResourceSearchSources(signal)
  const mode = data.sources.find(s => s.key === 'tg_web')?.proxy_mode
  const useTelegram = includeTelegram ?? (mode === 'outbound_proxy' || mode === 'env_proxy')
  const keys: ResourceSearchSourceKey[] = ['mikan', useTelegram ? 'tg_web' : 'net']
  for (const key of keys) {
    signal.throwIfAborted()
    if (!data.sources.some(s => s.key === key && s.enabled)) {
      data = await patchResourceSearchSource(key, { enabled: true }, signal)
    }
  }
  return { data, keys }
}

export async function checkinJuyingSource() {
  const { data } = await http.post<ResourceSearchSourceCheckinResult>('/resource-search/sources/juying/checkin', {})
  return data
}

export async function checkinRe0Source(isGambler?: boolean) {
  const body = isGambler === undefined ? {} : { is_gambler: Boolean(isGambler) }
  const { data } = await http.post<ResourceSearchSourceCheckinResult>('/resource-search/sources/re0/checkin', body)
  return data
}

export type TgUserSearchTestResult = {
  ok: boolean
  error?: string | null
  keyword: string
  scope: string
  searched_chats: number
  truncated_chats: number
  reused_session: boolean
  count: number
  items: Array<{
    taskname?: string
    shareurl?: string
    channel?: string
    datetime?: string
    content?: string
  }>
  latency_ms: number
}

export async function testTgUserSearch(payload: { keyword: string; limit?: number; scope?: string }, signal?: AbortSignal) {
  const { data } = await http.post<TgUserSearchTestResult>('/resource-search/sources/tg_user/test', payload, {
    timeout: 30000, signal,
  })
  return data
}

export async function fetchTaskSuggestions(
  q: string,
  d: number,
  drive_type?: string | null,
  sources?: string[] | null,
  drive_types?: string[] | null,
  force?: boolean,
  opts?: {
    tmdb_id?: number | null
    media_type?: string | null
    season?: number | null
    signal?: AbortSignal
    refresh?: boolean
  },
) {
  const params: any = { q, d }
  if (opts?.refresh) params.refresh = true
  const dt = String(drive_type || '').trim()
  if (dt) params.drive_type = dt
  const dts = (drive_types || []).map((x) => String(x || '').trim()).filter(Boolean)
  if (!dt && dts.length) params.drive_types = dts.join(',')
  const src = (sources || []).map((x) => String(x || '').trim()).filter(Boolean)
  if (src.length) params.sources = src.join(',')
  if (force) params.force = true
  if (opts?.tmdb_id && opts.tmdb_id > 0) params.tmdb_id = opts.tmdb_id
  if (opts?.media_type) params.media_type = opts.media_type
  if (opts?.season && opts.season > 0) params.season = opts.season
  const { data } = await http.get<TaskSuggestionResponse>('/tasks/suggestions', { params, timeout: 60000, signal: opts?.signal })
  return data
}

export async function verifyTaskSuggestions(shareurls: string[], account_name?: string | null, signal?: AbortSignal) {
  const urls = (shareurls || []).map((x) => String(x || '').trim()).filter(Boolean)
  if (!urls.length) return { items: [], total: 0, valid: 0, invalid: 0 } as TaskSuggestionVerifyResponse
  const { data } = await http.post<TaskSuggestionVerifyResponse>(
    '/tasks/suggestions/verify',
    { shareurls: urls, account_name: account_name ?? null },
    { signal, timeout: 120000, headers: { 'X-Retryable': '1', 'X-Silent-Toast': '1' } },
  )
  return data
}
