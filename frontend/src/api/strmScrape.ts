import { http } from '@/api/http'
import type {
  ScrapeMode,
  StrmScrapeAiApplyResult,
  StrmScrapeAiApproval,
  StrmScrapeAiPreviewResult,
  StrmScrapeDirItem,
  StrmScrapeItem,
  StrmScrapeListResult,
  StrmScrapeOrphan,
  StrmScrapeProgress,
} from '@/types/strmScrape'

const SILENT = { headers: { 'X-Silent-Toast': '1' } }

export async function fetchScrapeItems(
  params: {
    status?: string
    media_type?: string
    dir_prefix?: string
    q?: string
    only_missing_nfo?: boolean
    locked?: boolean
    identify_source?: string
    page?: number
    page_size?: number
  },
  signal?: AbortSignal,
) {
  const { data } = await http.get<StrmScrapeListResult>('/strm-scrape/items', { ...SILENT, params, signal })
  return data
}

export async function fetchScrapeDirs(signal?: AbortSignal) {
  const { data } = await http.get<StrmScrapeDirItem[]>('/strm-scrape/dirs', { ...SILENT, signal })
  return data
}

export async function refreshScrapeIndex() {
  const { data } = await http.post<{ ok: boolean; total: number; added: number; updated: number; removed: number; message: string }>(
    '/strm-scrape/refresh-index',
    {},
    { ...SILENT, timeout: 120000 },
  )
  return data
}

export async function runScrape(payload: {
  mode: ScrapeMode
  dir_prefix?: string | null
  item_ids?: number[]
  statuses?: string[] | null
  only_missing_nfo?: boolean
  q?: string | null
  download_images?: boolean
  download_episode_thumbs?: boolean
  notify_emby?: boolean
  async_mode?: boolean
  auto_refresh_index?: boolean
  concurrency?: number
  tmdb_qps?: number
}) {
  const { data } = await http.post<{
    ok: boolean
    async?: boolean
    reused?: boolean
    job_id?: string | null
    scraped?: number
    skipped?: number
    failed?: number
    message: string
    progress?: StrmScrapeProgress
  }>(
    '/strm-scrape/run',
    payload,
    { ...SILENT, timeout: payload.async_mode ? 30000 : 300000 },
  )
  return data
}

export async function stopScrape() {
  const { data } = await http.post<{ ok: boolean; stopped: boolean; progress?: StrmScrapeProgress }>(
    '/strm-scrape/stop',
    {},
    SILENT,
  )
  return data
}

export async function fetchScrapeProgress(signal?: AbortSignal) {
  const { data } = await http.get<StrmScrapeProgress>('/strm-scrape/progress', {
    ...SILENT,
    params: { _t: Date.now() },
    signal,
  })
  return data
}

export async function scrapeSingleItem(itemId: number, downloadImages = true, notifyEmby = true) {
  const { data } = await http.post<StrmScrapeItem>(
    `/strm-scrape/items/${itemId}/scrape`,
    {},
    { ...SILENT, params: { download_images: downloadImages, notify_emby: notifyEmby }, timeout: 60000 },
  )
  return data
}

export async function rematchScrapeItem(
  itemId: number,
  payload: {
    media_type: 'movie' | 'tv'
    tmdb_id: number
    title?: string | null
    year?: number | null
    season?: number | null
    episode?: number | null
    lock?: boolean
    rescrape?: boolean
    download_images?: boolean
    apply_to_dir?: boolean
  },
) {
  const { data } = await http.post<StrmScrapeItem>(`/strm-scrape/items/${itemId}/rematch`, payload, {
    ...SILENT,
    timeout: 60000,
  })
  return data
}

export async function toggleScrapeItemLock(itemId: number, locked: boolean) {
  const { data } = await http.patch<StrmScrapeItem>(`/strm-scrape/items/${itemId}/lock`, { locked }, SILENT)
  return data
}

export async function batchLockScrapeItems(itemIds: number[], locked: boolean) {
  const { data } = await http.post<{ ok: boolean; updated: number; locked: boolean }>(
    '/strm-scrape/items/batch-lock',
    { item_ids: itemIds, locked },
    SILENT,
  )
  return data
}

export async function previewScrapeAiFallback(
  payload: {
    item_ids?: number[]
    dir_prefix?: string | null
    statuses?: string[]
    only_missing_nfo?: boolean
    q?: string | null
    max_works?: number
  },
  signal?: AbortSignal,
) {
  const { data } = await http.post<StrmScrapeAiPreviewResult>('/strm-scrape/ai-preview', payload, {
    ...SILENT,
    timeout: 180000,
    signal,
  })
  return data
}

export async function applyScrapeAiFallback(payload: {
  approvals: StrmScrapeAiApproval[]
  missed_item_ids?: number[]
  download_images?: boolean
  download_episode_thumbs?: boolean
  notify_emby?: boolean
  concurrency?: number
  tmdb_qps?: number
  start_scrape?: boolean
}) {
  const { data } = await http.post<StrmScrapeAiApplyResult>('/strm-scrape/ai-apply', payload, {
    ...SILENT,
    timeout: 60000,
  })
  return data
}

export async function fetchScrapeOrphans() {
  const { data } = await http.get<StrmScrapeOrphan[]>('/strm-scrape/orphans')
  return data
}

export async function cleanScrapeOrphans(relPaths?: string[]) {
  const { data } = await http.post<{ ok: boolean; deleted: number; failed: string[] }>(
    '/strm-scrape/orphans/clean',
    { rel_paths: relPaths || null },
    SILENT,
  )
  return data
}
