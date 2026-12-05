import { http } from '@/api/http'

// ---------------- Scheme A: CAS Automation ----------------
export interface CasAutomationConfig {
  enabled: boolean
  event_trigger_enabled: boolean
  debounce_seconds: number
  schedule_enabled: boolean
  schedule_hour: number
  schedule_minute: number
  fast_compute_only: boolean
  max_files_per_run: number
  max_bytes_per_run_gb: number
  quiet_window_enabled: boolean
  quiet_window_start: string
  quiet_window_end: string
  account_ids: number[]
  target_account_ids: number[]
}

export interface CasAutomationRuntime {
  last_run_at: string | null
  last_trigger: string | null
  last_summary: string
  last_submitted_tasks: string[]
  last_deferred_files: number
  last_skipped_busy: number
  within_quiet_window: boolean
  pending_debounce: Array<{
    account_id: number
    dir_count: number
    file_count: number
    sources: string[]
    enqueued_at: string | null
  }>
}

export interface CasAutomationStatus {
  config: CasAutomationConfig
  runtime: CasAutomationRuntime
}

export async function fetchCasAutomationStatus(): Promise<CasAutomationStatus> {
  const { data } = await http.get<CasAutomationStatus>('/dl302/cas/automation')
  return data
}

export async function updateCasAutomationConfig(payload: CasAutomationConfig): Promise<CasAutomationStatus> {
  const { data } = await http.put<CasAutomationStatus>('/dl302/cas/automation', payload)
  return data
}

export async function runCasAutomationNow(payload?: {
  account_id?: number | null
  force_ignore_quiet?: boolean
}): Promise<{
  ok: boolean
  summary: string
  submitted_tasks: string[]
  deferred_files: number
  skipped_busy: number
}> {
  const { data } = await http.post('/dl302/cas/automation/run', payload || { force_ignore_quiet: true })
  return data
}

// ---------------- Scheme B: Built-in Read-Only WebDAV (/dav/) ----------------
export interface WebDavAccountItem {
  id: string
  username: string
  enabled: boolean
  allowed_roots: string[]
  allow_proxy_fallback: boolean | null
  effective_allow_proxy_fallback: boolean
  note: string
  created_at: string
  updated_at: string
  last_access_at: string | null
  last_client_ua: string | null
  request_count: number
}

export interface WebDavTemplates {
  dav_endpoint: string
  lucky_template: string
  frp_nginx_template: string
}

export interface WebDavConfigResponse {
  enabled: boolean
  public_base_url: string
  default_allow_proxy_fallback: boolean
  max_auth_failures_per_minute: number
  accounts: WebDavAccountItem[]
  templates: WebDavTemplates
  available_roots: string[]
}

export interface WebDavSelfTestResult {
  ok: boolean
  enabled: boolean
  checks: Array<{
    name: string
    ok: boolean
    detail: string
  }>
}

export async function fetchWebDavConfig(): Promise<WebDavConfigResponse> {
  const { data } = await http.get<WebDavConfigResponse>('/webdav/config')
  return data
}

export async function updateWebDavConfig(payload: {
  enabled: boolean
  public_base_url: string
  default_allow_proxy_fallback: boolean
  max_auth_failures_per_minute: number
}): Promise<WebDavConfigResponse> {
  const { data } = await http.put<WebDavConfigResponse>('/webdav/config', payload)
  return data
}

export async function createWebDavAccount(payload: {
  username: string
  password: string
  enabled: boolean
  allowed_roots: string[]
  allow_proxy_fallback: boolean | null
  note: string
}): Promise<WebDavAccountItem> {
  const { data } = await http.post<WebDavAccountItem>('/webdav/accounts', payload)
  return data
}

export async function updateWebDavAccount(
  accountId: string,
  payload: {
    username?: string
    password?: string
    enabled?: boolean
    allowed_roots?: string[]
    allow_proxy_fallback?: boolean | null
    clear_proxy_fallback_override?: boolean
    note?: string
  },
): Promise<WebDavAccountItem> {
  const { data } = await http.put<WebDavAccountItem>(`/webdav/accounts/${encodeURIComponent(accountId)}`, payload)
  return data
}

export async function deleteWebDavAccount(accountId: string): Promise<{ deleted: boolean; id: string }> {
  const { data } = await http.delete(`/webdav/accounts/${encodeURIComponent(accountId)}`)
  return data
}

export async function runWebDavSelfTest(): Promise<WebDavSelfTestResult> {
  const { data } = await http.post<WebDavSelfTestResult>('/webdav/self-test')
  return data
}
