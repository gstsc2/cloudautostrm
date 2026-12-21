import { http } from '@/api/http'

export type QuickSearchEntityKind = 'task' | 'drive_account' | 'monitor_source' | 'workflow'

export interface QuickSearchItem {
  id: string
  entity_id: number | string
  kind: QuickSearchEntityKind
  group: string
  label: string
  desc: string
  badge: string
  enabled: boolean
  to: string
}

export interface QuickSearchResponse {
  query: string
  items: QuickSearchItem[]
  counts: Record<string, number>
}

export async function fetchQuickSearch(
  q: string,
  options?: { limit?: number; signal?: AbortSignal },
): Promise<QuickSearchResponse> {
  const limit = Math.max(1, Math.min(10, Number(options?.limit ?? 5) || 5))
  const { data } = await http.get<QuickSearchResponse>('/system/quick-search', {
    params: { q, limit },
    signal: options?.signal,
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}
