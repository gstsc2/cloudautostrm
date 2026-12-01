import { http } from '@/api/http'
import type {
  ScrapeMode,
  StrmScrapeDirItem,
  StrmScrapeItem,
  StrmScrapeListResult,
  StrmScrapeOrphan,
  StrmScrapeProgress,
} from '@/types/strmScrape'

const SILENT = { headers: { 'X-Silent-Toast': '1' } }

export async function fetchScrapeItems(params: {
  status?: string
  media_type?: string
  dir_prefix?: string
  q?: string
  only_missing_nfo?: boolean
  page?: number
  page_size?: number
}) {
  const { data } = await http.get<StrmScrapeListResult>('/strm-scrape/items', { params })
  return data
}

export async function fetchScrapeDirs() {
  const { data } = await http.get<StrmScrapeDirItem[]>('/strm-scrape/dirs')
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
  download_images?: boolean
  download_episode_thumbs?: boolean
}) {
  const { data } = await http.post<{ ok: boolean; scraped: number; skipped: number; failed: number; message: string }>(
    '/strm-scrape/run',
    payload,
    { ...SILENT, timeout: 300000 },
  )
  return data
}

export async function stopScrape() {
  const { data } = await http.post<{ ok: boolean; stopped: boolean }>('/strm-scrape/stop', {}, SILENT)
  return data
}

export async function fetchScrapeProgress() {
  const { data } = await http.get<StrmScrapeProgress>('/strm-scrape/progress')
  return data
}

export async function scrapeSingleItem(itemId: number, downloadImages = true) {
  const { data } = await http.post<StrmScrapeItem>(
    `/strm-scrape/items/${itemId}/scrape`,
    {},
    { ...SILENT, params: { download_images: downloadImages }, timeout: 60000 },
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
