import { http } from './http'

// 授权操作由页面提供中文反馈，避免重复提示和直接展示服务端错误信息。
const silent = { headers: { 'X-Silent-Toast': '1' } }

export type LicenseState =
  | 'pro_active' | 'grace' | 'fallback_active' | 'legacy_grace'
  | 'expired_degraded' | 'revoked' | 'device_mismatch' | 'time_untrusted' | 'invalid_cert'
  | 'online_recheck_required' | 'none'

export interface LicenseEffectivePolicy {
  tier: 'pro' | 'standard'
  state: LicenseState
  degraded: boolean
  allow_multi_account_pool: boolean
  allow_strict_lease: boolean
  allow_reverse_proxy_8097: boolean
  allow_webdav: boolean
  allow_cas_auto_rematerialize: boolean
  allow_rules_hot_update: boolean
  allow_115_flat_scan?: boolean
  allow_pan123_ephemeral?: boolean
  allow_smart_wash?: boolean
  allow_ai_identify?: boolean
  allow_ai_assistant?: boolean
  allow_openlist_pro?: boolean
  allow_pro_mediainfo_cache?: boolean
  max_concurrent_proxy_streams: number
}

export interface LicenseAndRulesStatus {
  app_version: string
  device_id: string
  tier: 'pro' | 'standard'
  state: LicenseEffectivePolicy['state']
  plan?: string
  device_label?: string
  offline_until?: string | null
  offline_grace_days_remaining?: number | null
  offline_grace_total_days?: number
  last_verified_at?: string | null
  revoke_reason?: string
  clock_rolled_back?: boolean
  features?: string[]
  capabilities_mask?: number
  degraded: boolean
  days_remaining: number | null
  expires_at: string | null
  grace_until: string | null
  legacy_grace_until: string | null
  fallback_max_version: string | null
  max_seats: number
  seats_used: number
  masked_key: string
  server_url: string
  effective_policy: LicenseEffectivePolicy
  rules_bundle: {
    source: string
    version: string
    etag: string
    updated_at: string | null
    extra_audio_noise_count: number
  }
}

export interface LicenseBoundDevice {
  device_id: string
  device_id_masked?: string
  device_label?: string
  bound_at: string | null
  last_heartbeat_at: string | null
  is_current?: boolean
}

export interface LicenseDevices {
  max_seats: number
  seats_used: number
  devices: LicenseBoundDevice[]
  remaining_swaps_24h?: number
}

interface LicenseServer {
  server_url?: string | null
}

interface LicenseKeyPayload extends LicenseServer {
  license_key: string
}

export async function fetchLicenseStatus(signal?: AbortSignal) {
  const { data } = await http.get<LicenseAndRulesStatus>('/license/status', { ...silent, signal })
  return data
}

export async function activateLicense(payload: {
  license_key?: string
  device_label?: string | null
  server_url?: string | null
  offline_cert_json?: string | null
}) {
  const { data } = await http.post<LicenseAndRulesStatus>('/license/activate', payload, silent)
  return data
}

export async function deactivateLicense(payload?: { license_key?: string | null; server_url?: string | null }) {
  const { data } = await http.post<LicenseAndRulesStatus & { remote_unbound?: boolean }>('/license/deactivate', payload || {}, silent)
  return data
}

export async function fetchLicenseDevices(payload: LicenseKeyPayload, signal?: AbortSignal) {
  const { data } = await http.post<LicenseDevices>('/license/devices', payload, { ...silent, signal })
  return data
}

export async function selfUnbindLicenseDevice(payload: LicenseKeyPayload & { target_device_id: string; swap_tx_id?: string }) {
  const { data } = await http.post<{
    ok: boolean
    unbound_device_id: string
    seats_used: number
    remaining_swaps_24h?: number
    seat_epoch?: number
    idempotent_replay?: boolean
  }>('/license/self-unbind', payload, silent)
  return data
}

export async function swapLicenseDevice(payload: LicenseKeyPayload & {
  target_device_id: string
  swap_tx_id: string
  device_label?: string | null
}) {
  const { data } = await http.post<LicenseAndRulesStatus & {
    swap_tx_id?: string
    idempotent_replay?: boolean
    remaining_swaps_24h?: number
  }>('/license/swap', payload, silent)
  return data
}

export async function triggerLicenseHeartbeat(payload?: LicenseServer) {
  const { data } = await http.post<LicenseAndRulesStatus | { ok: boolean }>('/license/heartbeat', payload || {}, silent)
  return data
}

export interface RulesBundleCounts {
  anime_subgroups: number
  pt_release_groups: number
  anime_identify_rules: number
  noise_tokens: number
  title_prefixes: number
}

export interface RulesBundleStatus {
  version: string
  updated_at: string | null
  source: string
  signature_verified: boolean
  last_checked_at: string | null
  counts: RulesBundleCounts
  sample_titles: string[]
}

export async function fetchRulesBundleStatus(signal?: AbortSignal) {
  const { data } = await http.get<RulesBundleStatus>('/license/rules-bundle', { ...silent, signal })
  return data
}

export async function refreshRulesBundle(payload?: { server_url?: string | null; rules_url?: string | null; force?: boolean }) {
  const { data } = await http.post<{
    ok: boolean
    updated: boolean
    not_modified?: boolean
    offline_fallback?: boolean
    gated_by_policy?: boolean
    source: string
    version?: string
    updated_at?: string | null
    signature_verified?: boolean
    last_checked_at?: string | null
    counts?: RulesBundleCounts
    sample_titles?: string[]
    message?: string
  }>('/license/rules-bundle/refresh', payload || {}, silent)
  return data
}
