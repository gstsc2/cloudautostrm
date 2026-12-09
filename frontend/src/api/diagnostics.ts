import { http } from '@/api/http'
import type { ActiveWriteLease } from '@/types/dashboard'

export interface DiagnosticLogSource {
  name: string
  rel_path: string
  size_bytes: number
  updated_at: string
  is_diagnostic: boolean
}

export interface PostIngestPendingBatch {
  key: string
  storage_kind: string
  account_id: number
  changed_count: number
  removed_count: number
  triggers: string[]
  enqueued_at: string
}

export interface PostIngestRecentRun {
  run_id: string
  key: string
  trigger: string
  started_at: string
  finished_at: string
  duration_ms: number
  stages: Record<string, string>
  errors: Record<string, string>
}

export interface PostIngestStats {
  pending_batches: PostIngestPendingBatch[]
  pending_count: number
  running_stage: string | null
  merged_events: number
  total_runs: number
  failed_stages: number
  stage_durations_ms: Record<string, number>
  recent_runs: PostIngestRecentRun[]
}

export interface BackgroundJobNamespaceStats {
  queued: number
  running: number
  retained: number
  max_concurrency: number
  priority: string
  label: string
}

export interface BackgroundJobsStats {
  max_workers: number
  queued_total: number
  running_total: number
  active_total: number
  shutdown: boolean
  ephemeral: {
    max_workers: number
    running: number
    queued: number
    submitted_total: number
  }
  namespaces: Record<string, BackgroundJobNamespaceStats>
}

export interface OutboundProbeDomainStats {
  limit: number
  active: number
}

export interface OutboundProbeSourceStats {
  source_key: string
  state: 'closed' | 'open' | 'half_open' | string
  consecutive_failures: number
  cooldown_remaining_s: number
  cooldown_reason: string
  last_error: string
  total_calls: number
  total_failures: number
  fast_skips: number
}

export interface OutboundProbesStats {
  max_workers: number
  inflight_count: number
  single_flight_hits: number
  fast_skips_total: number
  domains: Record<string, OutboundProbeDomainStats>
  sources: Record<string, OutboundProbeSourceStats>
}

export interface CacheFreshnessStats {
  pending_dirty_dirs: Record<string, string[]>
  pending_dirty_count: number
  inflight_refreshes: Array<{ account_id: number; path: string }>
  inflight_count: number
  coalesced_count: number
  self_heal_hits: number
  cooldown_skips: number
  dirty_flushes: number
  adapter_cache_invalidations: number
  change_events_emitted: number
  monitor_wakeups: number
  internal_hook?: Record<string, unknown>
  local_watcher?: Record<string, unknown>
  sidecar_mirror?: Record<string, unknown>
}

export interface EdgeGatewayTelemetry {
  webhooks_sent: number
  webhooks_failed: number
  last_webhook_at: string | null
  last_webhook_error: string | null
  resolves_total: number
  resolves_failed: number
  auth_failures: number
  rate_limited_total?: number
  last_resolve_at: string | null
  heartbeats_total?: number
  last_heartbeat_at?: string | null
  active_pair_codes: number
  nonce_cache_size: number
}

export interface DriveRuntimeAccountHealthItem {
  state: 'healthy' | 'rate_limited' | 'risk_control' | 'protocol_drift' | string
  cooldown_remaining_sec: number
  rate_limit_hits: number
  risk_hits: number
  protocol_drift_hits: number
  drive_type: string
  channel: string
  last_reason: string
}

export interface DriveRuntimeProtocolDriftItem {
  drive_type: string
  channel: string
  hits: number
  active: boolean
  cooldown_remaining_sec: number
  last_reason: string
  last_seen_at: string
}

export interface DriveRuntimeStats {
  app_role: string
  dual_process_playback: boolean
  account_health: Record<string, DriveRuntimeAccountHealthItem>
  protocol_drift: DriveRuntimeProtocolDriftItem[]
  probe_shield: {
    throttled_probe_requests: number
    max_concurrent_per_drive: number
    probe_rps: number
  }
  life_115_realtime?: Record<string, unknown>
  local_watcher?: Record<string, unknown>
  internal_hook?: Record<string, unknown>
  sidecar_mirror?: Record<string, unknown>
}

export interface DiagnosticStatus {
  enabled: boolean
  current_level: string
  restore_level: string
  logs_dir: string
  collected_bytes: number
  collected_files: number
  total_log_bytes: number
  single_file_cap_bytes: number
  backup_count: number
  disk_cap_bytes: number
  bundle_logs_cap_bytes: number
  log_sources: DiagnosticLogSource[]
  active_writes?: ActiveWriteLease[]
  cache_freshness?: CacheFreshnessStats
  post_ingest?: PostIngestStats
  background_jobs?: BackgroundJobsStats
  outbound_probes?: OutboundProbesStats
  edge_gateway?: EdgeGatewayTelemetry
  drive_runtime?: DriveRuntimeStats
  dl2_playback?: {
    source: 'playback_process' | 'local' | 'unreachable' | string
    enabled?: boolean
    cache_size?: number
    hits?: number
    misses?: number
    hit_rate?: number
    errors_total?: number
    negative_cache?: { size: number; hits: number; misses: number; ttl_sec: number }
    proxy_cache?: {
      hits: number
      misses: number
      hit_rate?: number
      upstream_connect_errors?: number
      upstream_4xx?: number
      upstream_5xx?: number
      head_fallbacks?: number
    }
    reverse_proxy?: {
      enabled: boolean
      running: boolean
      metrics?: {
        hijack_302_hits: number
        hijack_fallbacks: number
        playbackinfo_rewrites: number
      }
    }
    error?: string
  }
}

export async function fetchDiagnosticStatus(): Promise<DiagnosticStatus> {
  const { data } = await http.get<DiagnosticStatus>('/diagnostics/status', {
    params: { _t: Date.now() },
  })
  return data
}

export async function updateDiagnosticMode(enabled: boolean): Promise<DiagnosticStatus> {
  const { data } = await http.put<DiagnosticStatus>('/diagnostics/mode', { enabled })
  return data
}

export async function clearDiagnosticLogs(): Promise<{
  ok: boolean
  deleted_files: number
  freed_bytes: number
  status: DiagnosticStatus
}> {
  const { data } = await http.post<{
    ok: boolean
    deleted_files: number
    freed_bytes: number
    status: DiagnosticStatus
  }>('/diagnostics/clear-logs')
  return data
}

export async function downloadDiagnosticBundle(): Promise<{ blob: Blob; filename: string }> {
  const resp = await http.get<Blob>('/diagnostics/bundle', {
    responseType: 'blob',
    timeout: 120000,
  })
  const cd = String(resp.headers?.['content-disposition'] || '')
  const match = /filename="?([^";]+)"?/i.exec(cd)
  const fallback = `cloudautostrm-diagnostic-${new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19)}.zip`
  return {
    blob: resp.data,
    filename: match?.[1] || fallback,
  }
}
