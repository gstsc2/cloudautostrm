import axios from 'axios'
import { http } from '@/api/http'

export type PtMediaCategory = 'movie' | 'tv' | 'anime' | 'documentary' | 'uhd_bluray' | 'default'
export type PtSourceCategoryHint = 'auto' | 'movie' | 'tv' | 'anime' | 'documentary' | 'uhd_bluray'
export type PtSourceProtocol = 'rss' | 'torznab'
export type PtPromoMode = 'free_only' | 'half_or_free' | 'any'
export type PtMissingPromoPolicy = 'skip' | 'allow'
export type PtHrRetireMode = 'never' | 'after_hr_hours'
export type PtTorrentScope = 'managed' | 'all'
export type PtTorrentActionType = 'pause' | 'resume' | 'delete'

export const PT_TIERS = [
  '4k_remux',
  '4k_bluray',
  '4k_web_dv_hdr',
  '4k_web',
  '1080p_remux',
  '1080p_bluray',
  '1080p_web',
  '720p',
] as const

export type PtTierKey = (typeof PT_TIERS)[number]

export const PT_MEDIA_CATEGORY_LABELS: Record<PtMediaCategory, string> = {
  movie: '电影',
  tv: '剧集',
  anime: '动漫',
  documentary: '纪录片',
  uhd_bluray: '4K 原盘',
  default: '默认兜底',
}

export const PT_SOURCE_CATEGORY_HINT_LABELS: Record<PtSourceCategoryHint, string> = {
  auto: '自动识别',
  movie: '电影',
  tv: '剧集',
  anime: '动漫',
  documentary: '纪录片',
  uhd_bluray: '4K 原盘',
}

export const PT_TIER_LABELS: Record<string, string> = {
  '4k_remux': '4K Remux',
  '4k_bluray': '4K 蓝光原盘/压制',
  '4k_web_dv_hdr': '4K WEB 杜比/HDR',
  '4k_web': '4K WEB',
  '1080p_remux': '1080p Remux',
  '1080p_bluray': '1080p BluRay',
  '1080p_web': '1080p WEB',
  '720p': '720p',
}

export const PT_PROMO_MODE_LABELS: Record<PtPromoMode, string> = {
  free_only: '仅零下载量优惠（Free / 2xFree）',
  half_or_free: '50% 优惠或零下载量优惠',
  any: '不限优惠',
}

export const PT_MISSING_PROMO_LABELS: Record<PtMissingPromoPolicy, string> = {
  skip: '保守跳过（推荐保号）',
  allow: '放行并标注未知优惠',
}

export const PT_PROMO_BADGE_LABELS: Record<string, string> = {
  '2xfree': '2x 零下载量优惠',
  free: '零下载量优惠',
  half: '50% 优惠',
  normal: '常规计费',
  unknown: '优惠未知',
}

export interface PtQbConnectionConfig {
  url: string
  username: string
  password: string
  has_password?: boolean
  verify_ssl: boolean
  qb_path_prefix: string
  local_path_prefix: string
  managed_tag: string
  disk_pause_threshold_gb: number
  rss_poll_interval_min: number
}

export interface PtSourceItem {
  id: string
  name: string
  protocol: PtSourceProtocol
  url: string
  rss_url: string
  api_key: string
  url_masked?: string
  has_api_key?: boolean
  has_rss_url?: boolean
  allow_lan: boolean
  category_hint: PtSourceCategoryHint
  rss_auto_push: boolean
  enabled: boolean
}

export interface PtCategoryRouteRule {
  media_type: PtMediaCategory
  qb_category: string
  save_path: string
  organize_target_dir: string
  dl_limit_kbps: number
  up_limit_kbps: number
}

export interface PtQualityAndSafetyPolicy {
  tier_order: string[]
  allow_raw_disc: boolean
  min_tier: string
  prefer_chinese_sub: boolean
  prefer_official_group: boolean
  exclude_dv_profile5_only: boolean
  exclude_cam_and_trailer: boolean
  official_groups: string[]
  include_regex: string
  exclude_regex: string
  skip_hr: boolean
  promo_mode: PtPromoMode
  missing_promo_policy: PtMissingPromoPolicy
  min_seeders: number
  min_size_mb: number
  max_size_gb: number
  dedup_same_work_episode: boolean
  allow_quality_upgrade: boolean
}

export interface PtSeedingAndOrganizePolicy {
  auto_hardlink_on_complete: boolean
  trigger_emby_refresh_after_link: boolean
  auto_retire_enabled: boolean
  retire_only_managed: boolean
  min_seed_hours: number
  hr_retire_mode: PtHrRetireMode
  hr_min_seed_hours: number
  target_ratio: number
  max_seed_days: number
  retire_delete_source_files: boolean
}

export interface PtNotifyPolicy {
  on_download_started: boolean
  on_download_completed: boolean
  on_torrent_error: boolean
  on_disk_space_low: boolean
}

export interface PtBrushReservedConfig {
  enabled: boolean
  free_only_enforced: boolean
  max_concurrent_downloading: number
  max_daily_upload_gb: number
  dynamic_dl_limit_kbps: number
  dynamic_up_limit_kbps: number
  min_leechers: number
  max_seeders: number
  min_size_gb: number
  max_size_gb: number
}

export interface PtSubscriptionItem {
  id: string
  title: string
  season: number | null
  tmdb_id: number | null
  category: PtMediaCategory
  min_tier: string | null
  skip_hr: boolean
  promo_mode: PtPromoMode
  enabled: boolean
  downloaded_episodes?: string[]
}

export interface PtPollSummary {
  pushed: number
  skipped: number
  errors: number
}

export interface PtQbPluginConfig {
  qb: PtQbConnectionConfig
  subscriptions: PtSubscriptionItem[]
  sources: PtSourceItem[]
  category_routes: PtCategoryRouteRule[]
  filter_policy: PtQualityAndSafetyPolicy
  seeding_policy: PtSeedingAndOrganizePolicy
  notify_policy: PtNotifyPolicy
  brush_reserved: PtBrushReservedConfig
  last_rss_summary?: PtPollSummary | null
  last_rss_poll_at?: number | null
}

export interface PtQbServerState {
  free_space_on_disk: number
  dl_info_speed: number
  up_info_speed: number
}

export interface PtQbTestResult extends PtQbServerState {
  ok: boolean
  webapi_version: string
}

export interface PtFeedPreviewItem {
  title: string
  guid_hash: string
  source_id: string
  size_bytes: number
  pub_date: string
  seeders: number | null
  leechers: number | null
  promo: string
  infohash: string
  is_hr: boolean
}

export interface PtSourcePreviewResult {
  items: PtFeedPreviewItem[]
  has_promo_fields: boolean
  has_hr_fields: boolean
}

export interface PtSearchCandidate extends PtFeedPreviewItem {
  category: PtMediaCategory | string
  episode: string
  tier: string
  tier_rank: number
  dedup_key: string
  score: number
  reject_reason: string
  accepted: boolean
  promo_unknown_warn: boolean
}

export interface PtSourceError {
  source_id: string
  code: string
  message: string
}

export interface PtSearchResult {
  items: PtSearchCandidate[]
  errors: PtSourceError[]
}

export interface PtPollResult {
  summary: PtPollSummary
  pushed: PtSearchCandidate[]
  skipped: PtSearchCandidate[]
  errors: PtSourceError[]
}

export interface PtTorrentItem {
  hash: string
  name: string
  progress: number
  dlspeed: number
  upspeed: number
  eta: number
  ratio: number
  seeding_time: number
  state: string
  size: number
  category: string
  tags: string
  save_path: string
  is_hr?: boolean
  promo?: string
  hardlinked_at?: number | null
  hardlink_dest?: string | null
  error: string
}

export interface PtTorrentsResult {
  items: PtTorrentItem[]
  server_state: PtQbServerState
}

export interface PtRetireCandidate {
  infohash: string
  name: string
  will_retire: boolean
  reason: string
  seeding_hours: number
  ratio: number
  hardlink_verified: boolean
  will_delete_files: boolean
}

export interface PtRetireResult {
  items: PtRetireCandidate[]
  dry_run: boolean
}

export function createDefaultCategoryRoutes(): PtCategoryRouteRule[] {
  const types: PtMediaCategory[] = ['movie', 'tv', 'anime', 'documentary', 'uhd_bluray', 'default']
  return types.map((media_type) => ({
    media_type,
    qb_category: '',
    save_path: '',
    organize_target_dir: '',
    dl_limit_kbps: 0,
    up_limit_kbps: 0,
  }))
}

export function createDefaultPtQbConfig(): PtQbPluginConfig {
  return {
    qb: {
      url: '',
      username: 'admin',
      password: '',
      has_password: false,
      verify_ssl: true,
      qb_path_prefix: '',
      local_path_prefix: '',
      managed_tag: 'cas_pt',
      disk_pause_threshold_gb: 50,
      rss_poll_interval_min: 15,
    },
    subscriptions: [],
    sources: [],
    category_routes: createDefaultCategoryRoutes(),
    filter_policy: {
      tier_order: [...PT_TIERS],
      allow_raw_disc: false,
      min_tier: '1080p_web',
      prefer_chinese_sub: true,
      prefer_official_group: true,
      exclude_dv_profile5_only: false,
      exclude_cam_and_trailer: true,
      official_groups: [
        'MTeam',
        'FRDS',
        'WiKi',
        'CMCT',
        'Beast',
        'CHD',
        'HDSky',
        'OurBits',
        'PTer',
        'TTG',
        'DoA',
        'HHWEB',
        'ADWeb',
        'LeagueWEB',
      ],
      include_regex: '',
      exclude_regex: '',
      skip_hr: true,
      promo_mode: 'free_only',
      missing_promo_policy: 'skip',
      min_seeders: 2,
      min_size_mb: 300,
      max_size_gb: 120,
      dedup_same_work_episode: true,
      allow_quality_upgrade: false,
    },
    seeding_policy: {
      auto_hardlink_on_complete: false,
      trigger_emby_refresh_after_link: true,
      auto_retire_enabled: false,
      retire_only_managed: true,
      min_seed_hours: 72,
      hr_retire_mode: 'never',
      hr_min_seed_hours: 168,
      target_ratio: 2.0,
      max_seed_days: 30,
      retire_delete_source_files: false,
    },
    notify_policy: {
      on_download_started: true,
      on_download_completed: true,
      on_torrent_error: true,
      on_disk_space_low: true,
    },
    brush_reserved: {
      enabled: false,
      free_only_enforced: true,
      max_concurrent_downloading: 2,
      max_daily_upload_gb: 0,
      dynamic_dl_limit_kbps: 0,
      dynamic_up_limit_kbps: 0,
      min_leechers: 3,
      max_seeders: 20,
      min_size_gb: 5,
      max_size_gb: 120,
    },
    last_rss_summary: null,
    last_rss_poll_at: null,
  }
}

export function mergePtQbConfig(raw?: Partial<PtQbPluginConfig> | null): PtQbPluginConfig {
  const base = createDefaultPtQbConfig()
  if (!raw) return base
  const existingRoutes = new Map<PtMediaCategory, PtCategoryRouteRule>()
  for (const r of base.category_routes) existingRoutes.set(r.media_type, { ...r })
  for (const r of raw.category_routes || []) {
    existingRoutes.set(r.media_type, {
      media_type: r.media_type,
      qb_category: r.qb_category ?? '',
      save_path: r.save_path ?? '',
      organize_target_dir: r.organize_target_dir ?? '',
      dl_limit_kbps: Number(r.dl_limit_kbps ?? 0),
      up_limit_kbps: Number(r.up_limit_kbps ?? 0),
    })
  }
  return {
    qb: { ...base.qb, ...(raw.qb || {}) },
    subscriptions: (raw.subscriptions || []).map((s) => ({
      ...s,
      season: s.season ?? null,
      tmdb_id: s.tmdb_id ?? null,
      min_tier: s.min_tier ?? null,
      downloaded_episodes: Array.isArray(s.downloaded_episodes) ? [...s.downloaded_episodes] : [],
    })),
    sources: (raw.sources || []).map((s) => ({ ...s })),
    category_routes: Array.from(existingRoutes.values()),
    filter_policy: {
      ...base.filter_policy,
      ...(raw.filter_policy || {}),
      tier_order:
        Array.isArray(raw.filter_policy?.tier_order) && raw.filter_policy.tier_order.length
          ? [...raw.filter_policy.tier_order]
          : [...base.filter_policy.tier_order],
      official_groups: Array.isArray(raw.filter_policy?.official_groups)
        ? [...raw.filter_policy.official_groups]
        : [...base.filter_policy.official_groups],
    },
    seeding_policy: { ...base.seeding_policy, ...(raw.seeding_policy || {}) },
    notify_policy: { ...base.notify_policy, ...(raw.notify_policy || {}) },
    brush_reserved: { ...base.brush_reserved, ...(raw.brush_reserved || {}) },
    last_rss_summary: raw.last_rss_summary ?? null,
    last_rss_poll_at: raw.last_rss_poll_at ?? null,
  }
}

export function sanitizeSourceForSave(source: PtSourceItem): Omit<PtSourceItem, 'url_masked' | 'has_api_key' | 'has_rss_url'> {
  const isRss = source.protocol === 'rss'
  return {
    id: source.id.trim(),
    name: source.name.trim(),
    protocol: source.protocol,
    url: isRss ? '' : source.url.trim(),
    rss_url: isRss ? source.rss_url.trim() : '',
    api_key: isRss ? '' : source.api_key.trim(),
    allow_lan: isRss ? false : Boolean(source.allow_lan),
    category_hint: source.category_hint,
    rss_auto_push: Boolean(source.rss_auto_push),
    enabled: Boolean(source.enabled),
  }
}

/**
 * 组装保存配置请求体：完整保留存量后端字段与 brush_reserved / notify_policy，
 * 同时剥离只读回显字段以严格匹配后端 Pydantic extra="forbid" 契约。
 */
export function buildPtQbConfigSavePayload(
  draft: PtQbPluginConfig,
  persistedBaseline?: PtQbPluginConfig | null,
): Record<string, unknown> {
  const base = persistedBaseline ? mergePtQbConfig(persistedBaseline) : createDefaultPtQbConfig()
  const merged = mergePtQbConfig(draft)
  const { has_password: _hp, ...qbClean } = merged.qb
  return {
    qb: {
      ...qbClean,
      url: qbClean.url.trim(),
      username: qbClean.username.trim(),
      qb_path_prefix: qbClean.qb_path_prefix.trim(),
      local_path_prefix: qbClean.local_path_prefix.trim(),
      managed_tag: qbClean.managed_tag.trim() || base.qb.managed_tag || 'cas_pt',
      verify_ssl: Boolean(qbClean.verify_ssl),
      disk_pause_threshold_gb: Math.max(1, Math.round(Number(qbClean.disk_pause_threshold_gb) || 50)),
      rss_poll_interval_min: Math.max(5, Math.min(720, Math.round(Number(qbClean.rss_poll_interval_min) || 15))),
    },
    sources: merged.sources.map((s) => sanitizeSourceForSave(s)),
    subscriptions: merged.subscriptions.map((sub) => ({
      id: sub.id.trim(),
      title: sub.title.trim(),
      season: sub.season === null || sub.season === undefined || Number.isNaN(Number(sub.season)) ? null : Number(sub.season),
      tmdb_id:
        sub.tmdb_id === null || sub.tmdb_id === undefined || Number.isNaN(Number(sub.tmdb_id)) || Number(sub.tmdb_id) <= 0
          ? null
          : Number(sub.tmdb_id),
      category: sub.category,
      min_tier: sub.min_tier || null,
      skip_hr: Boolean(sub.skip_hr),
      promo_mode: sub.promo_mode,
      enabled: Boolean(sub.enabled),
    })),
    category_routes: merged.category_routes.map((r) => ({
      media_type: r.media_type,
      qb_category: r.qb_category.trim(),
      save_path: r.save_path.trim(),
      organize_target_dir: r.organize_target_dir.trim(),
      dl_limit_kbps: Math.max(0, Math.round(Number(r.dl_limit_kbps) || 0)),
      up_limit_kbps: Math.max(0, Math.round(Number(r.up_limit_kbps) || 0)),
    })),
    filter_policy: {
      ...base.filter_policy,
      ...merged.filter_policy,
      allow_raw_disc: Boolean(merged.filter_policy.allow_raw_disc),
      prefer_chinese_sub: Boolean(merged.filter_policy.prefer_chinese_sub),
      prefer_official_group: Boolean(merged.filter_policy.prefer_official_group),
      exclude_dv_profile5_only: Boolean(merged.filter_policy.exclude_dv_profile5_only),
      exclude_cam_and_trailer: Boolean(merged.filter_policy.exclude_cam_and_trailer),
      skip_hr: Boolean(merged.filter_policy.skip_hr),
      dedup_same_work_episode: Boolean(merged.filter_policy.dedup_same_work_episode),
      allow_quality_upgrade: Boolean(merged.filter_policy.allow_quality_upgrade),
      min_seeders: Math.max(0, Math.round(Number(merged.filter_policy.min_seeders) || 0)),
      min_size_mb: Math.max(0, Math.round(Number(merged.filter_policy.min_size_mb) || 0)),
      max_size_gb: Math.max(1, Math.round(Number(merged.filter_policy.max_size_gb) || 120)),
      include_regex: merged.filter_policy.include_regex.trim(),
      exclude_regex: merged.filter_policy.exclude_regex.trim(),
    },
    seeding_policy: {
      ...base.seeding_policy,
      ...merged.seeding_policy,
      auto_hardlink_on_complete: Boolean(merged.seeding_policy.auto_hardlink_on_complete),
      trigger_emby_refresh_after_link: Boolean(merged.seeding_policy.trigger_emby_refresh_after_link),
      auto_retire_enabled: Boolean(merged.seeding_policy.auto_retire_enabled),
      retire_only_managed: Boolean(merged.seeding_policy.retire_only_managed),
      retire_delete_source_files: Boolean(merged.seeding_policy.retire_delete_source_files),
      min_seed_hours: Math.max(1, Math.round(Number(merged.seeding_policy.min_seed_hours) || 72)),
      hr_min_seed_hours: Math.max(24, Math.round(Number(merged.seeding_policy.hr_min_seed_hours) || 168)),
      target_ratio: Math.max(0.1, Number(merged.seeding_policy.target_ratio) || 2.0),
      max_seed_days: Math.max(1, Math.round(Number(merged.seeding_policy.max_seed_days) || 30)),
    },
    notify_policy: {
      ...base.notify_policy,
      ...merged.notify_policy,
      on_download_started: Boolean(merged.notify_policy.on_download_started),
      on_download_completed: Boolean(merged.notify_policy.on_download_completed),
      on_torrent_error: Boolean(merged.notify_policy.on_torrent_error),
      on_disk_space_low: Boolean(merged.notify_policy.on_disk_space_low),
    },
    brush_reserved: {
      ...base.brush_reserved,
      ...merged.brush_reserved,
      enabled: Boolean(merged.brush_reserved.enabled),
      free_only_enforced: Boolean(merged.brush_reserved.free_only_enforced),
      max_concurrent_downloading: Math.max(1, Math.min(20, Math.round(Number(merged.brush_reserved.max_concurrent_downloading) || 2))),
      max_daily_upload_gb: Math.max(0, Math.round(Number(merged.brush_reserved.max_daily_upload_gb) || 0)),
      dynamic_dl_limit_kbps: Math.max(0, Math.round(Number(merged.brush_reserved.dynamic_dl_limit_kbps) || 0)),
      dynamic_up_limit_kbps: Math.max(0, Math.round(Number(merged.brush_reserved.dynamic_up_limit_kbps) || 0)),
      min_leechers: Math.max(0, Math.round(Number(merged.brush_reserved.min_leechers) || 3)),
      max_seeders: Math.max(0, Math.round(Number(merged.brush_reserved.max_seeders) || 20)),
      min_size_gb: Math.max(0, Math.round(Number(merged.brush_reserved.min_size_gb) || 5)),
      max_size_gb: Math.max(1, Math.round(Number(merged.brush_reserved.max_size_gb) || 120)),
    },
  }
}

export function generatePtIdentifier(prefix: 'src' | 'sub'): string {
  const rand = Math.floor(Math.random() * 0xffffffff)
    .toString(16)
    .padStart(8, '0')
  return `${prefix}_${rand}`
}

export function isPtQbAbortError(err: unknown): boolean {
  if (!err || typeof err !== 'object') return false
  const maybe = err as { name?: string; code?: string }
  return axios.isCancel(err) || maybe.name === 'CanceledError' || maybe.name === 'AbortError' || maybe.code === 'ERR_CANCELED'
}

export function extractPtQbErrorMessage(err: unknown, fallback = '操作失败'): string {
  const e = err as { response?: { data?: { message?: string; detail?: string } }; message?: string } | null
  return e?.response?.data?.message || e?.response?.data?.detail || e?.message || fallback
}

export function formatPtBytes(bytes?: number | null): string {
  const n = Number(bytes ?? 0)
  if (!Number.isFinite(n) || n <= 0) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let val = n
  let idx = 0
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024
    idx += 1
  }
  return `${val >= 100 || idx === 0 ? val.toFixed(0) : val.toFixed(2)} ${units[idx]}`
}

export function formatPtSpeed(bytesPerSec?: number | null): string {
  const n = Number(bytesPerSec ?? 0)
  if (!Number.isFinite(n) || n <= 0) return '0 B/s'
  return `${formatPtBytes(n)}/s`
}

export function formatPtEta(seconds?: number | null): string {
  const s = Number(seconds ?? -1)
  if (!Number.isFinite(s) || s < 0 || s >= 8_640_000) return '—'
  if (s === 0) return '已完成'
  if (s < 60) return `${Math.round(s)} 秒`
  const mins = Math.floor(s / 60)
  if (mins < 60) return `${mins} 分`
  const hours = Math.floor(mins / 60)
  if (hours < 24) return `${hours} 时 ${mins % 60} 分`
  const days = Math.floor(hours / 24)
  return `${days} 天 ${hours % 24} 时`
}

export function formatPtSeedDuration(seconds?: number | null): string {
  const s = Number(seconds ?? 0)
  if (!Number.isFinite(s) || s <= 0) return '0 小时'
  const hours = s / 3600
  if (hours < 24) return `${hours.toFixed(1)} 小时`
  const days = Math.floor(hours / 24)
  const remHours = Math.round(hours % 24)
  return `${days} 天 ${remHours} 时`
}

export function formatPtUnixTime(unixSeconds?: number | null): string {
  if (!unixSeconds || !Number.isFinite(unixSeconds)) return '暂无记录'
  return new Date(unixSeconds * 1000).toLocaleString('zh-CN', { hour12: false })
}

export function getPtTorrentStateLabel(state?: string | null): string {
  const map: Record<string, string> = {
    downloading: '下载中',
    forcedDL: '强制下载',
    metaDL: '拉取元数据',
    stalledDL: '等待做种者',
    queuedDL: '排队下载',
    pausedDL: '已暂停',
    stoppedDL: '已暂停',
    uploading: '做种上传',
    forcedUP: '强制做种',
    stalledUP: '保种待命',
    queuedUP: '排队做种',
    pausedUP: '保种暂停',
    stoppedUP: '保种暂停',
    checkingDL: '校验中',
    checkingUP: '校验中',
    checkingResumeData: '恢复校验',
    moving: '移动中',
    error: '任务异常',
    missingFiles: '文件缺失',
    unknown: '状态未知',
  }
  const key = String(state || '')
  return map[key] || key || '未知'
}

export function isPtTorrentPaused(state?: string | null): boolean {
  const key = String(state || '')
  return key === 'pausedDL' || key === 'stoppedDL' || key === 'pausedUP' || key === 'stoppedUP'
}

// ===== 12 个真实后端接口封装（均支持 AbortSignal） =====

export async function fetchPtQbConfig(signal?: AbortSignal): Promise<PtQbPluginConfig> {
  const { data } = await http.get<PtQbPluginConfig>('/pt-qb/config', {
    headers: { 'X-Silent-Toast': '1' },
    signal,
  })
  return mergePtQbConfig(data)
}

export async function savePtQbConfig(
  draft: PtQbPluginConfig,
  persistedBaseline?: PtQbPluginConfig | null,
  signal?: AbortSignal,
): Promise<PtQbPluginConfig> {
  const payload = buildPtQbConfigSavePayload(draft, persistedBaseline)
  const { data } = await http.put<PtQbPluginConfig>('/pt-qb/config', payload, {
    headers: { 'X-Silent-Toast': '1' },
    signal,
  })
  return mergePtQbConfig(data)
}

export async function testPtQbConnection(
  qb: PtQbConnectionConfig,
  signal?: AbortSignal,
): Promise<PtQbTestResult> {
  const { has_password: _hp, ...qbClean } = qb
  const { data } = await http.post<PtQbTestResult>(
    '/pt-qb/qb/test',
    {
      qb: {
        ...qbClean,
        url: qbClean.url.trim(),
        username: qbClean.username.trim(),
        qb_path_prefix: qbClean.qb_path_prefix.trim(),
        local_path_prefix: qbClean.local_path_prefix.trim(),
        managed_tag: qbClean.managed_tag.trim() || 'cas_pt',
        verify_ssl: Boolean(qbClean.verify_ssl),
      },
    },
    {
      headers: { 'X-Silent-Toast': '1' },
      signal,
    },
  )
  return data
}

export async function testPtQbSource(
  payload: { source_id: string } | { source: PtSourceItem },
  signal?: AbortSignal,
): Promise<PtSourcePreviewResult> {
  const body = 'source_id' in payload ? { source_id: payload.source_id } : { source: sanitizeSourceForSave(payload.source) }
  const { data } = await http.post<PtSourcePreviewResult>('/pt-qb/sources/test', body, {
    headers: { 'X-Silent-Toast': '1' },
    signal,
  })
  return data
}

export async function searchPtQbTorrents(
  payload: { query: string; source_id?: string | null; accepted_only: boolean },
  signal?: AbortSignal,
): Promise<PtSearchResult> {
  const { data } = await http.post<PtSearchResult>(
    '/pt-qb/search',
    {
      query: payload.query.trim(),
      source_id: payload.source_id || null,
      accepted_only: Boolean(payload.accepted_only),
    },
    {
      headers: { 'X-Silent-Toast': '1' },
      signal,
    },
  )
  return data
}

export async function pushPtQbTorrent(
  payload: {
    source_id: string
    guid_hash: string
    query?: string
    category?: PtMediaCategory | null
  },
  signal?: AbortSignal,
): Promise<PtSearchCandidate & { infohash: string }> {
  const { data } = await http.post<PtSearchCandidate & { infohash: string }>(
    '/pt-qb/push',
    {
      source_id: payload.source_id,
      guid_hash: payload.guid_hash,
      query: (payload.query || '').trim(),
      category: payload.category || null,
    },
    {
      headers: { 'X-Silent-Toast': '1' },
      signal,
    },
  )
  return data
}

export async function pollPtQbRss(signal?: AbortSignal): Promise<PtPollResult> {
  const { data } = await http.post<PtPollResult>('/pt-qb/rss/poll', undefined, {
    headers: { 'X-Silent-Toast': '1' },
    signal,
  })
  return data
}

export async function pollPtQbSubscriptions(signal?: AbortSignal): Promise<PtPollResult> {
  const { data } = await http.post<PtPollResult>('/pt-qb/subscriptions/poll', undefined, {
    headers: { 'X-Silent-Toast': '1' },
    signal,
  })
  return data
}

export async function fetchPtQbTorrents(
  scope: PtTorrentScope = 'managed',
  signal?: AbortSignal,
): Promise<PtTorrentsResult> {
  const { data } = await http.get<PtTorrentsResult>('/pt-qb/torrents', {
    params: { scope },
    headers: { 'X-Silent-Toast': '1' },
    signal,
  })
  return data
}

export async function runPtQbTorrentAction(
  payload: {
    infohash: string
    action: PtTorrentActionType
    delete_files?: boolean
    force_hr_confirm?: boolean
  },
  signal?: AbortSignal,
): Promise<{ ok: boolean }> {
  const { data } = await http.post<{ ok: boolean }>(
    '/pt-qb/torrents/action',
    {
      infohash: payload.infohash,
      action: payload.action,
      delete_files: Boolean(payload.delete_files),
      force_hr_confirm: Boolean(payload.force_hr_confirm),
    },
    {
      headers: { 'X-Silent-Toast': '1' },
      signal,
    },
  )
  return data
}

export async function hardlinkPtQbTorrent(
  infohash: string,
  signal?: AbortSignal,
): Promise<{ hardlink_dest: string }> {
  const { data } = await http.post<{ hardlink_dest: string }>(
    `/pt-qb/torrents/${encodeURIComponent(infohash)}/hardlink`,
    undefined,
    {
      headers: { 'X-Silent-Toast': '1' },
      signal,
    },
  )
  return data
}

export async function retirePtQbTorrents(
  dryRun = true,
  signal?: AbortSignal,
): Promise<PtRetireResult> {
  const { data } = await http.post<PtRetireResult>(
    '/pt-qb/retire',
    { dry_run: Boolean(dryRun) },
    {
      headers: { 'X-Silent-Toast': '1' },
      signal,
    },
  )
  return data
}
