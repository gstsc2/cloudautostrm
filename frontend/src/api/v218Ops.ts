/**
 * v2.18.0 新增运维与安全 API 封装（T5 一键体检 / T6 调度日历 / T7 播放质量 / T8 凭据健康 / T9 Web Push）
 * 类型锚定 OpenAPI 生成的 @/types/api.gen（T12）。
 */
import { http } from '@/api/http'
import type { paths } from '@/types/api.gen'

export type OpenApiSelfcheckRunResponse =
  paths['/api/selfcheck/run']['post']['responses'][202]['content']['application/json']
export type OpenApiSchedulerCalendarResponse =
  paths['/api/system/scheduler-calendar']['get']['responses'][200]['content']['application/json']
export type OpenApiPlaybackQualitySummaryResponse =
  paths['/api/playback/quality-summary']['get']['responses'][200]['content']['application/json']
export type OpenApiCredentialsHealthResponse =
  paths['/api/credentials/health']['get']['responses'][200]['content']['application/json']
export type OpenApiPushVapidResponse =
  paths['/api/push/vapid-public-key']['get']['responses'][200]['content']['application/json']

// ---------------- T5: Selfcheck ----------------
export interface SelfcheckCheckItem {
  group: string
  name: string
  title: string
  status: 'pass' | 'warn' | 'fail' | 'skip'
  duration_ms: number
  message: string
  evidence?: unknown
  recommendation?: string | null
  priority?: number
}

export interface SelfcheckRecommendation {
  priority: number
  group: string
  check: string
  title: string
  status: string
  action: string
  fix_route?: string | null
  fix_label?: string | null
}

export interface SelfcheckJobState {
  job_id: string
  status: 'queued' | 'running' | 'completed' | 'failed' | 'timeout' | 'cancelled'
  started_at: string
  finished_at: string | null
  duration_ms: number
  include_drive_scan: boolean
  progress: {
    stage: string
    done: number
    total: number
    message: string
  }
  summary: {
    pass: number
    warn: number
    fail: number
    skip: number
    total: number
  }
  checks: SelfcheckCheckItem[]
  recommendations: SelfcheckRecommendation[]
  error?: string | null
}

export async function startSelfcheck(payload?: {
  include_drive_scan?: boolean
  include_api_smoke?: boolean
  include_static?: boolean
  timeout_seconds?: number
}) {
  const { data } = await http.post<{ ok: boolean; job_id: string; status: string; message: string }>(
    '/selfcheck/run',
    payload || {},
  )
  return data
}

export async function fetchSelfcheckJobs(limit = 10) {
  const { data } = await http.get<{ items: SelfcheckJobState[] }>('/selfcheck/jobs', { params: { limit } })
  return data
}

export async function fetchSelfcheckJob(jobId: string) {
  const { data } = await http.get<SelfcheckJobState>(`/selfcheck/jobs/${encodeURIComponent(jobId)}`)
  return data
}

export async function downloadSelfcheckReport(jobId: string) {
  const { data } = await http.get<Blob>(`/selfcheck/report/${encodeURIComponent(jobId)}.md`, {
    responseType: 'blob',
  })
  return data
}

// ---------------- T6: Scheduler Calendar ----------------
export interface SchedulerCalendarJob {
  id: string
  name: string
  category: string
  module: string
  trigger: string
  func: string
  next_run_time: string | null
  jitter_seconds: number
  enabled: boolean
  source: string
  last_run_at: string | null
  last_duration_ms: number | null
  last_status: string | null
  fail_count: number
  total_runs: number
}

export interface SchedulerHeatmapCell {
  hour_iso: string
  hour_label: string
  date_label: string
  fire_count: number
  max_per_minute: number
  has_conflict: boolean
}

export interface SchedulerConflictBucket {
  minute: string
  local_time: string
  count: number
  job_ids: string[]
  job_names: string[]
}

export interface SchedulerCalendarResult {
  generated_at: string
  hours: number
  timezone: string
  total_jobs: number
  enabled_jobs: number
  conflict_count: number
  jobs: SchedulerCalendarJob[]
  hourly_heatmap: SchedulerHeatmapCell[]
  conflicts: SchedulerConflictBucket[]
  quota?: Record<string, any>
}

export async function fetchSchedulerCalendar(hours = 24) {
  const { data } = await http.get<SchedulerCalendarResult>('/system/scheduler-calendar', { params: { hours } })
  return data
}

// ---------------- T7: Playback Quality ----------------
export interface PlaybackQualityWorkItem {
  work_title: string
  plays: number
  errors: number
  errors_4xx: number
  errors_5xx: number
  error_rate: number
  error_stage_distribution: Record<string, number>
  avg_ttfb_ms: number
  proxy_mode_distribution: Record<string, number>
  cache_hit_rate: number
  transcode_ratio: number
  drives: string[]
  last_played_at: string
  sample_path: string
  last_error: string | null
}

export interface PlaybackQualitySummary {
  hours: number
  total_plays: number
  total_errors: number
  errors_4xx: number
  errors_5xx: number
  error_rate: number
  avg_ttfb_ms: number
  cache_hit_rate: number
  transcode_ratio: number
  error_stage_distribution: Record<string, number>
  proxy_mode_distribution: Record<string, number>
  works: PlaybackQualityWorkItem[]
}

export async function fetchPlaybackQualitySummary(hours: string | number = '24') {
  const { data } = await http.get<PlaybackQualitySummary>('/playback/quality-summary', { params: { hours } })
  return data
}

export async function fetchPlaybackQualityTop(kind: 'error' | 'slow' = 'error', limit = 20, hours: string | number = '24') {
  const { data } = await http.get<{ kind: string; hours: number; limit: number; items: PlaybackQualityWorkItem[] }>(
    '/playback/quality/top',
    { params: { kind, limit, hours } },
  )
  return data
}

// ---------------- T8: Credentials Health ----------------
export interface CredentialAccountHealthItem {
  id: number
  name: string
  drive_type: string
  enabled: boolean
  runtime_status: string
  has_credential: boolean
  credential_age_days: number | null
  credential_updated_at: string | null
  last_verified_at: string | null
  probe_fail_count: number
  last_error: string | null
  token_missing_302: boolean
  expires_hint: string
}

export interface CredentialSecretHealthItem {
  key: string
  label: string
  present: boolean
  length: number
  rotatable: boolean
  rotated_at: string | null
  age_days: number | null
  warning: string | null
}

export interface CredentialEncryptionItem {
  table: string
  table_label: string
  row_id: number
  label: string
  column: string
  hint?: string
}

export interface CredentialEncryptionAudit {
  scanned_tables: number
  encrypted_ok: number
  plaintext_count: number
  corrupted_count: number
  all_encrypted: boolean
  plaintext_items: CredentialEncryptionItem[]
  corrupted_items: CredentialEncryptionItem[]
}

export interface CredentialsHealthResult {
  generated_at: string
  secrets_file_exists: boolean
  accounts: CredentialAccountHealthItem[]
  secrets: CredentialSecretHealthItem[]
  encryption_audit?: CredentialEncryptionAudit
  summary: {
    accounts_total: number
    accounts_warning: number
    secrets_total: number
    secrets_present: number
    encrypted_fields?: number
    plaintext_fields?: number
    corrupted_fields?: number
  }
}

export async function fetchCredentialsHealth() {
  const { data } = await http.get<CredentialsHealthResult>('/credentials/health')
  return data
}

export async function encryptPlaintextCredentials(payload?: { dry_run?: boolean; create_backup?: boolean }) {
  const { data } = await http.post<{
    ok: boolean
    dry_run: boolean
    backup_filename: string | null
    encrypted_fields: number
    affected_rows: number
    before: CredentialEncryptionAudit
    after: CredentialEncryptionAudit
    message: string
  }>('/credentials/encrypt-plaintext', payload || { dry_run: false, create_backup: true })
  return data
}

export async function cleanupUndecryptableCredentials(payload?: {
  dry_run?: boolean
  create_backup?: boolean
  targets?: Array<{ table: string; row_id: number; column: string }>
}) {
  const { data } = await http.post<{
    ok: boolean
    dry_run: boolean
    backup_filename: string | null
    cleaned_fields: number
    affected_rows: number
    matched_items: CredentialEncryptionItem[]
    cleaned_items: Array<CredentialEncryptionItem & { reset_to?: string }>
    before: CredentialEncryptionAudit
    after: CredentialEncryptionAudit
    message: string
  }>('/credentials/cleanup-undecryptable', payload || { dry_run: false, create_backup: true })
  return data
}

export async function rotateCredentialKey(key: string, confirm = true) {
  const { data } = await http.post<{
    ok: boolean
    key: string
    rotated_at: string
    new_length: number
    backup_filename: string
    relogin_required: boolean
    message: string
  }>(`/credentials/rotate/${encodeURIComponent(key)}`, { confirm })
  return data
}

// ---------------- T9: Web Push ----------------
export interface PushSubscriptionsResult {
  total: number
  enabled_count: number
  items: Array<{
    id: number
    endpoint_preview: string
    ua: string | null
    enabled: boolean
    fail_count: number
    created_at: string
    last_ok_at: string | null
  }>
}

export async function fetchVapidPublicKey() {
  const { data } = await http.get<{ public_key: string }>('/push/vapid-public-key')
  return data
}

export async function fetchPushSubscriptions() {
  const { data } = await http.get<PushSubscriptionsResult>('/push/subscriptions')
  return data
}

export async function subscribeWebPush(payload: {
  endpoint: string
  keys: { p256dh: string; auth: string }
  ua?: string
}) {
  const { data } = await http.post<{ ok: boolean; id: number; enabled: boolean }>('/push/subscribe', payload)
  return data
}

export async function unsubscribeWebPush(endpoint: string) {
  const { data } = await http.post<{ ok: boolean; unsubscribed: boolean }>('/push/unsubscribe', { endpoint })
  return data
}

export async function sendTestWebPush(payload?: { title?: string; body?: string; url?: string }) {
  const { data } = await http.post<{
    channel: string
    ok: boolean
    total: number
    sent: number
    failed: number
    disabled: number
    message?: string
  }>('/push/test', payload || {})
  return data
}
