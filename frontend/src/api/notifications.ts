import { http } from '@/api/http'
import type { NotificationConfig, NotificationTestResult } from '@/types/notifications'

export async function fetchNotificationConfig() {
  const response = await http.get<NotificationConfig>('/notifications/config')
  return response.data
}

export async function updateNotificationConfig(payload: { config: Record<string, any> }) {
  const response = await http.patch<NotificationConfig>('/notifications/config', payload)
  return response.data
}

export async function sendNotificationTest(payload: {
  title?: string
  content?: string
  channels?: string[]
  event_key?: string
  ctx?: Record<string, any>
}) {
  const response = await http.post<NotificationTestResult>('/notifications/test', payload)
  return response.data
}

export interface RiskAlertsConfig {
  enabled: boolean
  bypass_quiet_hours_for_critical: boolean
  cooldown_seconds: number
  ip_conflict_window_seconds: number
  ip_conflict_threshold: number
  surge_window_seconds: number
  surge_threshold: number
  failure_window_seconds: number
  failure_min_samples: number
  failure_rate_pct: number
}

const riskAlertsPath = '/notifications/risk-alerts-config'
const riskHeaders = { 'X-Silent-Toast': '1' }

export async function fetchRiskAlertsConfig(signal?: AbortSignal) {
  const { data } = await http.get<RiskAlertsConfig>(riskAlertsPath, { signal, headers: riskHeaders })
  return data
}

export async function updateRiskAlertsConfig(payload: RiskAlertsConfig, signal?: AbortSignal) {
  const { data } = await http.put<RiskAlertsConfig>(riskAlertsPath, payload, { signal, headers: riskHeaders })
  return data
}
