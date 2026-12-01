export type ScrapeMode = 'missing_only' | 'overwrite'

export type StrmScrapeItem = {
  id: number
  rel_path: string
  file_name: string
  dir_rel: string
  media_type: string | null
  title: string | null
  year: number | null
  season: number | null
  episode: number | null
  tmdb_id: number | null
  poster_path: string | null
  status: string
  locked: boolean
  has_nfo: boolean
  has_poster: boolean
  error: string | null
  metadata_json: string | null
  scraped_at: string | null
  updated_at: string | null
}

export type StrmScrapeSummary = {
  total: number
  scraped: number
  pending: number
  failed: number
  doubt: number
  missing_nfo: number
  locked: number
}

export type StrmScrapeListResult = {
  total: number
  page: number
  page_size: number
  summary: StrmScrapeSummary
  items: StrmScrapeItem[]
}

export type StrmScrapeDirItem = {
  dir: string
  label: string
  total: number
  missing_nfo: number
  failed: number
}

export type StrmScrapeOrphan = {
  rel_path: string
  size: number
  reason: string
}

export type StrmScrapeProgress = {
  running: boolean
  total: number
  processed: number
  scraped: number
  skipped: number
  failed: number
  current: string
  started_at: string | null
  finished_at: string | null
  message: string
}
