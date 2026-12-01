import { http } from '@/api/http'
import type { Cloud189FamilyItem, DriveAccountItem, DriveAccountLsdirCacheRefreshResult, DriveAccountLsdirCacheStatus, DriveTypeItem, PluginItem } from '@/types/extensions'

export async function fetchDriveAccounts() {
  const { data } = await http.get<DriveAccountItem[]>('/drive-accounts')
  return data
}

export async function fetchCloud189Families(accountId: number) {
  const { data } = await http.get<{ items: Cloud189FamilyItem[] }>(`/drive-accounts/${accountId}/cloud189/families`, {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data.items || []
}

export async function fetchDriveTypes() {
  const { data } = await http.get<DriveTypeItem[]>('/drive-accounts/types')
  return data
}

export async function createDriveAccount(payload: {
  name: string
  drive_type: string
  cookie?: string
  config?: Record<string, any>
  enabled: boolean
  is_default: boolean
  priority?: number
  capacity_warning_threshold?: number
}) {
  const { data } = await http.post<DriveAccountItem>('/drive-accounts', payload)
  return data
}

export async function updateDriveAccount(
  accountId: number,
  payload: Partial<{
    name: string
    cookie: string
    config: Record<string, any>
    enabled: boolean
    is_default: boolean
    priority: number
    capacity_warning_threshold: number
  }>,
) {
  const { data } = await http.patch<DriveAccountItem>(`/drive-accounts/${accountId}`, payload)
  return data
}

export async function fetchDriveAccountReferences(accountId: number) {
  const { data } = await http.get<{
    account_id: number
    account_name: string
    total: number
    references: Record<string, number>
  }>(`/drive-accounts/${accountId}/references`, {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export async function setDriveAccountStatus(accountId: number, enabled: boolean, options?: { silentToast?: boolean }) {
  const headers: Record<string, string> = {}
  if (options?.silentToast) headers['X-Silent-Toast'] = '1'
  const { data } = await http.patch<DriveAccountItem>(`/drive-accounts/${accountId}/status`, { enabled }, { headers })
  return data
}

export async function setDriveAccountDefault(accountId: number) {
  const { data } = await http.post<DriveAccountItem>(`/drive-accounts/${accountId}/default`)
  return data
}

export async function deleteDriveAccount(accountId: number, force = false) {
  const { data } = await http.delete<{ ok: boolean; disabled?: Record<string, number> }>(
    `/drive-accounts/${accountId}`,
    { params: force ? { force: true } : undefined },
  )
  return data
}

export async function probeDriveAccount(accountId: number, options?: { silentToast?: boolean }) {
  const headers: Record<string, string> = {}
  if (options?.silentToast) headers['X-Silent-Toast'] = '1'
  const { data } = await http.post<DriveAccountItem>(`/drive-accounts/${accountId}/probe`, null, { headers })
  return data
}

export async function refreshDriveAccountLsdirCache(accountId: number, payload?: { rescan_static?: boolean }) {
  const { data } = await http.post<DriveAccountLsdirCacheRefreshResult>(`/drive-accounts/${accountId}/lsdir-cache/refresh`, payload || {})
  return data
}

export async function fetchDriveAccountLsdirCacheStatuses() {
  const { data } = await http.get<{ items: DriveAccountLsdirCacheStatus[] }>('/drive-accounts/lsdir-cache/status', {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data.items || []
}

export async function signInDriveAccount(accountId: number, options?: { silentToast?: boolean }) {
  const headers: Record<string, string> = {}
  if (options?.silentToast) headers['X-Silent-Toast'] = '1'
  const { data } = await http.post(`/drive-accounts/${accountId}/sign-in`, null, {
    params: { async: 1 },
    headers,
  })
  return data as any
}

export async function getDriveAccountSignInJob(jobId: string) {
  const { data } = await http.get(`/drive-accounts/sign-in-jobs/${jobId}`)
  return data as any
}

export async function startDriveAccountAuth(accountId: number) {
  const { data } = await http.post<DriveAccountItem>(`/drive-accounts/${accountId}/auth/start`, null, {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export async function startDriveAccountOpenToken(accountId: number) {
  const { data } = await http.post<DriveAccountItem>(`/drive-accounts/${accountId}/auth/open-token/start`, null, {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export async function startDriveAccountSmsAuth(accountId: number, payload?: { phone?: string }) {
  const { data } = await http.post(`/drive-accounts/${accountId}/auth/sms/start`, payload || {}, {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data as {
    account_id: number
    drive_type: string
    method: 'sms'
    session_id: string
    payload: Record<string, any>
  }
}

export async function startPreCreateSmsAuth(payload: {
  drive_type: string
  phone?: string
  config?: Record<string, any>
}) {
  const { data } = await http.post('/drive-accounts/auth/sms/start', payload, {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data as {
    account_id: number
    drive_type: string
    method: 'sms'
    session_id: string
    payload: Record<string, any>
  }
}

export async function submitPreCreateSmsAuth(sessionId: string, code: string) {
  const { data } = await http.post(
    `/drive-accounts/auth/sms/${sessionId}/submit`,
    { code },
    { headers: { 'X-Silent-Toast': '1' } },
  )
  return data as {
    confirmed: boolean
    drive_type: string
    session_id: string
    config_patch: Record<string, any>
    message: string
  }
}

export async function startDriveAccountQrcodeAuth(accountId: number, payload?: { client_type?: string }) {
  const { data } = await http.post(`/drive-accounts/${accountId}/auth/qrcode/start`, payload || {}, {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data as any
}

export async function startPreCreateQrcodeAuth(payload: {
  drive_type: string
  client_type?: string
  config?: Record<string, any>
}) {
  const { data } = await http.post('/drive-accounts/auth/qrcode/start', payload, {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data as {
    account_id: number
    drive_type: string
    method: 'qrcode'
    session_id: string
    payload: Record<string, any>
  }
}

export async function pollPreCreateQrcodeAuth(sessionId: string, options?: { wait?: number }) {
  const { data } = await http.post(`/drive-accounts/auth/qrcode/${sessionId}/poll`, null, {
    params: options?.wait !== undefined ? { wait: options.wait } : undefined,
    timeout: 15000,
    headers: { 'X-Silent-Toast': '1' },
  })
  return data as {
    confirmed: boolean
    status: string
    message: string
    drive_type: string
    session_id: string
    payload: Record<string, any>
    config_patch: Record<string, any>
  }
}

export async function pollDriveAccountQrcodeAuth(sessionId: string, options?: { wait?: number }) {
  const { data } = await http.post<
    {
      confirmed: boolean
      status: string
      message?: string
      account_id?: number
      drive_type?: string
      session_id?: string
      payload?: Record<string, any>
      account?: DriveAccountItem
    } & Partial<DriveAccountItem>
  >(`/drive-accounts/auth/${sessionId}/qrcode/poll`, null, {
    params: options?.wait !== undefined ? { wait: options.wait } : undefined,
    timeout: 15000,
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export async function submitDriveAccountCaptcha(sessionId: string, code: string) {
  const { data } = await http.post<DriveAccountItem>(
    `/drive-accounts/auth/${sessionId}/captcha`,
    { code },
    { headers: { 'X-Silent-Toast': '1' } },
  )
  return data
}

export async function sendDriveAccountSms(sessionId: string, payload?: { phone?: string; captcha_code?: string }) {
  const { data } = await http.post(`/drive-accounts/auth/${sessionId}/sms/send`, payload || {}, {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data as any
}

export async function submitDriveAccountSms(sessionId: string, code: string) {
  const { data } = await http.post<DriveAccountItem>(
    `/drive-accounts/auth/${sessionId}/sms/submit`,
    { code },
    { headers: { 'X-Silent-Toast': '1' } },
  )
  return data
}

export async function fetchDriveAccountAuthSession(sessionId: string) {
  const { data } = await http.get(`/drive-accounts/auth/${sessionId}`, { headers: { 'X-Silent-Toast': '1' } })
  return data as any
}

export async function fetchDriveAccountProbeScheduler() {
  const { data } = await http.get('/drive-accounts/probe/scheduler')
  return data as any
}

export async function patchDriveAccountProbeScheduler(payload: Partial<{ enabled: boolean; crontab: string; timezone: string; enabled_only: boolean }>) {
  const { data } = await http.patch('/drive-accounts/probe/scheduler', payload)
  return data as any
}

export async function refreshDriveAccountProfiles() {
  const { data } = await http.post<DriveAccountItem[]>('/drive-accounts/refresh-profiles')
  return data
}

export async function fetchPlugins() {
  const { data } = await http.get<PluginItem[]>('/plugins')
  return data
}

export async function refreshPlugins() {
  const { data } = await http.post<PluginItem[]>('/plugins/refresh')
  return data
}

export async function updatePlugin(pluginKey: string, payload: Partial<{ enabled: boolean; priority: number; config: Record<string, any> }>) {
  const { data } = await http.patch<PluginItem>(`/plugins/${pluginKey}`, payload)
  return data
}

export async function fetchSyncPlugins() {
  const { data } = await http.get<PluginItem[]>('/sync-plugins')
  return data
}

export async function refreshSyncPlugins() {
  const { data } = await http.post<PluginItem[]>('/sync-plugins/refresh')
  return data
}

export async function updateSyncPlugin(pluginKey: string, payload: Partial<{ enabled: boolean; priority: number; config: Record<string, any> }>) {
  const { data } = await http.patch<PluginItem>(`/sync-plugins/${pluginKey}`, payload)
  return data
}

export interface PluginUploadPolicy {
  upload_enabled: boolean
  strict_ast: boolean
  max_bytes: number
  timeout_sec: number
  max_calls_per_min: number
  max_consecutive_errors: number
  default_disabled: boolean
  admin_only: boolean
}

export async function fetchPluginUploadPolicy() {
  const { data } = await http.get<PluginUploadPolicy>('/plugins/upload-policy', {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export async function downloadPluginTemplate(kind: 'cas' | 'sync') {
  const endpoint = kind === 'cas' ? '/plugins/template' : '/sync-plugins/template'
  const res = await http.get<Blob>(endpoint, { responseType: 'blob' })
  const filename = kind === 'cas' ? 'my_custom_webhook.py' : 'my_sync_webhook.py'
  return { blob: res.data, filename }
}

export async function uploadCustomPlugin(kind: 'cas' | 'sync', file: File, overwrite = false) {
  const endpoint = kind === 'cas' ? '/plugins/upload' : '/sync-plugins/upload'
  const form = new FormData()
  form.append('file', file)
  const { data } = await http.post<PluginItem>(endpoint, form, {
    params: { overwrite },
    headers: { 'Content-Type': 'multipart/form-data' },
  })
  return data
}

export async function deleteCustomPlugin(kind: 'cas' | 'sync', pluginKey: string) {
  const endpoint = kind === 'cas' ? `/plugins/${encodeURIComponent(pluginKey)}` : `/sync-plugins/${encodeURIComponent(pluginKey)}`
  const { data } = await http.delete<{ ok: boolean; plugin_key: string }>(endpoint)
  return data
}

export interface PluginDryRunResult {
  ok: boolean
  plugin_key: string
  kind: 'cas' | 'sync'
  class_name?: string
  is_active: boolean
  hooks: string[]
  task_before_tested?: boolean
  duration_ms: number
  message: string
  error: string | null
}

export interface PluginRuntimeLogEntry {
  at: string
  hook: string
  ok: boolean
  duration_ms: number
  message: string
  circuit_tripped?: boolean
}

export interface PluginRuntimeLogsResult {
  plugin_key: string
  consecutive_errors: number
  max_consecutive_errors: number
  circuit_open: boolean
  circuit_reason: string | null
  logs: PluginRuntimeLogEntry[]
}

export async function testCustomPlugin(kind: 'cas' | 'sync', pluginKey: string) {
  const endpoint = kind === 'cas' ? `/plugins/${encodeURIComponent(pluginKey)}/test` : `/sync-plugins/${encodeURIComponent(pluginKey)}/test`
  const { data } = await http.post<PluginDryRunResult>(endpoint)
  return data
}

export async function fetchCustomPluginLogs(kind: 'cas' | 'sync', pluginKey: string) {
  const endpoint = kind === 'cas' ? `/plugins/${encodeURIComponent(pluginKey)}/logs` : `/sync-plugins/${encodeURIComponent(pluginKey)}/logs`
  const { data } = await http.get<PluginRuntimeLogsResult>(endpoint)
  return data
}
