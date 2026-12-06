import { http } from '@/api/http'

export interface AgentProviderPreset {
  id: string
  label: string
  base_url: string
  model: string
}

export interface AgentSettings {
  enabled: boolean
  available: boolean
  use_shared_ai_config: boolean
  provider_preset: string
  base_url: string
  model: string
  model_override: string
  has_api_key: boolean
  api_key_masked: string
  effective_base_url: string
  effective_model: string
  effective_has_api_key: boolean
  effective_api_key_masked: string
  effective_source: 'shared_ai' | 'independent' | 'none'
  shared_ai_available: boolean
  shared_ai_base_url: string
  shared_ai_model: string
  timeout: number
  temperature: number
  max_tool_steps: number
  auto_execute_medium: boolean
  system_prompt_extra: string
  mascot_skin?: string
  mascot_size?: number | null
  mascot_mobile_size?: number | null
  presets: AgentProviderPreset[]
  updated_at: string | null
  updated_by: string | null
}

export interface AgentSettingsUpdatePayload {
  enabled?: boolean
  use_shared_ai_config?: boolean
  provider_preset?: string
  base_url?: string
  model?: string
  model_override?: string
  api_key?: string
  clear_api_key?: boolean
  timeout?: number
  temperature?: number
  max_tool_steps?: number
  auto_execute_medium?: boolean
  system_prompt_extra?: string
  mascot_skin?: string
  mascot_size?: number
  mascot_mobile_size?: number
}

export interface AgentTestResult {
  ok: boolean
  latency_ms?: number
  model?: string
  base_url?: string
  tool_calling_supported?: boolean
  reply_preview?: string
  message: string
}

export interface AgentToolItem {
  name: string
  category: string
  category_label: string
  label: string
  description: string
  default_risk: 'read' | 'medium' | 'high'
  required_permission: string | null
  allowed: boolean
}

export interface AgentSessionSummary {
  id: number
  title: string
  pending_approvals: number
  created_at: string | null
  updated_at: string | null
}

export interface AgentMessageItem {
  id: number
  session_id: number
  role: 'user' | 'assistant' | 'tool'
  content: string
  tool_calls: Array<{ id: string; type: string; function: { name: string; arguments: string } }> | null
  tool_name: string | null
  tool_call_id: string | null
  meta: Record<string, any> | null
  created_at: string | null
}

export interface AgentApprovalItem {
  id: number
  session_id: number
  tool_call_id: string
  tool_name: string
  risk_level: 'medium' | 'high'
  title: string
  summary: string
  arguments: Record<string, any>
  status: 'pending' | 'approved' | 'rejected' | 'executed' | 'failed'
  result: any
  decided_at: string | null
  created_at: string | null
}

export interface AgentSessionDetail {
  session: AgentSessionSummary
  messages: AgentMessageItem[]
  approvals: AgentApprovalItem[]
}

export interface AgentChatResponse extends AgentSessionDetail {
  ok: boolean
  new_messages: AgentMessageItem[]
  new_approvals: AgentApprovalItem[]
}

export async function fetchAgentSettings() {
  const { data } = await http.get<AgentSettings>('/ai-agent/settings')
  return data
}

export async function updateAgentSettings(payload: AgentSettingsUpdatePayload) {
  const { data } = await http.put<AgentSettings>('/ai-agent/settings', payload)
  return data
}

export async function testAgentSettings(payload?: {
  use_shared_ai_config?: boolean
  base_url?: string
  model?: string
  model_override?: string
  api_key?: string
}) {
  const { data } = await http.post<AgentTestResult>('/ai-agent/settings/test', payload || {}, { timeout: 45000 })
  return data
}

export async function fetchAgentTools() {
  const { data } = await http.get<{ total: number; items: AgentToolItem[] }>('/ai-agent/tools')
  return data
}

export async function fetchAgentSessions(limit = 40) {
  const { data } = await http.get<{ total: number; items: AgentSessionSummary[] }>('/ai-agent/sessions', {
    params: { limit },
  })
  return data
}

export async function createAgentSession(title?: string) {
  const { data } = await http.post<AgentSessionSummary>('/ai-agent/sessions', title ? { title } : {})
  return data
}

export async function fetchAgentSessionDetail(sessionId: number) {
  const { data } = await http.get<AgentSessionDetail>(`/ai-agent/sessions/${sessionId}`)
  return data
}

export async function deleteAgentSession(sessionId: number) {
  const { data } = await http.delete<{ ok: boolean; deleted_session_id: number }>(`/ai-agent/sessions/${sessionId}`)
  return data
}

export async function sendAgentChat(sessionId: number, content: string, images?: string[]) {
  const payload: { content: string; images?: string[] } = { content }
  if (images && images.length > 0) {
    payload.images = images
  }
  const { data } = await http.post<AgentChatResponse>(
    `/ai-agent/sessions/${sessionId}/chat`,
    payload,
    { timeout: 180000 },
  )
  return data
}

export async function approveAgentAction(approvalId: number) {
  const { data } = await http.post<AgentChatResponse>(
    `/ai-agent/approvals/${approvalId}/approve`,
    {},
    { timeout: 180000 },
  )
  return data
}

export async function rejectAgentAction(approvalId: number, reason?: string) {
  const { data } = await http.post<AgentChatResponse>(`/ai-agent/approvals/${approvalId}/reject`, {
    reason: reason || '',
  })
  return data
}

export interface WecomCallbackDiag {
  at: string
  method: string
  status: string
  from_user: string
  msg_preview: string
  detail: string
}

export interface WecomAgentConfig {
  enabled: boolean
  corp_id: string
  agent_id: string
  api_origin: string
  allowed_users: string[]
  allow_all_users?: boolean
  default_touser: string
  auto_save_links: boolean
  has_corp_secret: boolean
  has_token: boolean
  has_encoding_aes_key: boolean
  corp_secret: string
  token: string
  encoding_aes_key: string
  callback_path: string
  inherited_from_notify: boolean
  last_callback?: WecomCallbackDiag | null
}

export async function fetchWecomAgentConfig() {
  const { data } = await http.get<WecomAgentConfig>('/ai-agent/wecom')
  return data
}

export async function updateWecomAgentConfig(payload: {
  enabled?: boolean
  corp_id?: string
  corp_secret?: string
  agent_id?: string
  token?: string
  encoding_aes_key?: string
  api_origin?: string
  allowed_users?: string[] | string
  allow_all_users?: boolean
  default_touser?: string
  auto_save_links?: boolean
  sync_notify?: boolean
  notify_enabled?: boolean
}) {
  const { data } = await http.put<WecomAgentConfig>('/ai-agent/wecom', payload)
  return data
}

export async function testWecomAgentSend(toUser?: string) {
  const { data } = await http.post<{ ok: boolean; message: string }>('/ai-agent/wecom/test', {
    to_user: toUser || undefined,
  })
  return data
}

export interface WecomMenuResponse {
  ok: boolean
  default_buttons: Array<Record<string, any>>
  remote_buttons: Array<Record<string, any>> | null
  remote_error?: string | null
  remote_unsupported?: boolean
  remote_note?: string | null
  local_synced_buttons?: Array<Record<string, any>> | null
  local_synced_at?: string | null
}

export async function fetchWecomAgentMenu() {
  const { data } = await http.get<WecomMenuResponse>('/ai-agent/wecom/menu')
  return data
}

export async function syncWecomAgentMenu(buttons?: Array<Record<string, any>>) {
  const { data } = await http.post<{ ok: boolean; buttons: Array<Record<string, any>>; synced_at?: string | null; message: string }>(
    '/ai-agent/wecom/menu/sync',
    buttons ? { buttons } : {},
  )
  return data
}

export async function deleteWecomAgentMenu() {
  const { data } = await http.delete<{ ok: boolean; message: string }>('/ai-agent/wecom/menu')
  return data
}

export async function fetchAgentUploadBlob(sessionId: number, filename: string): Promise<Blob> {
  const { data } = await http.get<Blob>(
    `/ai-agent/sessions/${sessionId}/uploads/${encodeURIComponent(filename)}`,
    { responseType: 'blob' },
  )
  return data
}
