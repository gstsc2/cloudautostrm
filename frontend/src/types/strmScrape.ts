export type ScrapeMode = 'missing_only' | 'overwrite'

export type IdentifySourceKind = 'rule' | 'tmdb' | 'ai_hit' | 'ai_miss' | 'manual'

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
  identify_source?: IdentifySourceKind | string | null
  scraped_at: string | null
  updated_at: string | null
  applied_count?: number | null
  deferred_rescrape?: boolean | null
}

export type StrmScrapeSummary = {
  total: number
  scraped: number
  pending: number
  failed: number
  doubt: number
  missing_nfo: number
  locked: number
  ai_fallback?: number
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
  paused?: boolean
  pause_requested?: boolean
  stopped?: boolean
  stage?: 'idle' | 'indexing' | 'scraping' | 'cooling_down' | 'paused' | 'done' | string
  total: number
  processed: number
  scraped: number
  skipped: number
  failed: number
  works_total?: number
  works_done?: number
  percent?: number
  rate_per_sec?: number
  eta_seconds?: number | null
  elapsed_sec?: number
  tmdb_cache_hits?: number
  tmdb_api_calls?: number
  rate_limited_events?: number
  workers?: number
  tmdb_qps?: number
  current: string
  started_at: string | null
  finished_at: string | null
  message: string
}

export type StrmScrapeAiPreviewWork = {
  work_key: string
  sample_item_id: number
  item_ids: number[]
  item_count: number
  rel_path: string
  dir_rel: string
  file_name: string
  current_status: string
  current_error: string
  stage: string
  ai_status: 'ai_hit' | 'tmdb_hit' | 'ai_miss'
  verified: boolean
  media_type: string | null
  tmdb_id: number | null
  title: string | null
  year: number | null
  poster_path: string | null
  confidence: number
  reason: string
  elapsed_ms: number
  default_approved: boolean
}

export type StrmScrapeAiPreviewResult = {
  ok: boolean
  ai_configured: boolean
  ai_model: string
  elapsed_ms: number
  total_works: number
  total_items: number
  matched_works: number
  ai_hit_works: number
  tmdb_hit_works: number
  unmatched_works: number
  truncated_works: number
  skipped_locked?: number
  message: string
  items: StrmScrapeAiPreviewWork[]
}

export type StrmScrapeAiApproval = {
  item_ids: number[]
  media_type: 'movie' | 'tv'
  tmdb_id: number
  title?: string | null
  year?: number | null
  lock?: boolean
  source?: 'ai_hit' | 'tmdb_hit' | 'ai' | 'tmdb'
  reason?: string | null
}

export type StrmScrapeAiApplyResult = {
  ok: boolean
  applied_works: number
  applied_items: number
  skipped_locked?: number
  marked_missed: number
  deferred_rescrape?: boolean
  item_ids: number[]
  scrape?: {
    ok?: boolean
    reused?: boolean
    message?: string
    progress?: StrmScrapeProgress
  } | null
  message: string
}
