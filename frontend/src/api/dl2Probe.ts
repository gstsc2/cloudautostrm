import { http } from '@/api/http'

export interface Dl2DiagnosticHint {
  code: string
  severity: 'error' | 'warn' | 'info' | string
  title: string
  detail: string
  fix_route: string
  fix_label: string
}

export interface Dl2PlaybackProbeIn {
  strm_rel_path?: string
  url?: string
  drive?: string
  path?: string
  user_agent?: string
  quality?: string
  mode?: string
  nocache?: boolean
  probe_upstream?: boolean
}

export interface Dl2PlaybackProbeResult {
  ok: boolean
  drive?: string
  path?: string
  elapsed_ms: number
  stage1_input: Record<string, any>
  stage2_lookup: Record<string, any>
  stage3_resolve: Record<string, any>
  stage4_upstream: Record<string, any>
  hints: Dl2DiagnosticHint[]
}

export interface Dl2ExtendedStats {
  enabled?: boolean
  cache_size?: number
  hits?: number
  misses?: number
  hit_rate?: number
  warm_hit_ratio?: number
  errors_total?: number
  errors_by_code?: Record<string, number>
  recent_errors?: Array<{
    at: string
    drive: string
    code: string
    http_status: number | null
    detail: string
  }>
  negative_cache?: {
    enabled: boolean
    ttl_sec: number
    size: number
    hits: number
    misses: number
    entries_by_code: Record<string, number>
  }
  proxy_cache?: {
    enabled: boolean
    max_bytes: number
    used_bytes: number
    entries: number
    hits: number
    misses: number
    hit_rate?: number
    proxied_requests?: number
    upstream_connect_errors?: number
    upstream_4xx?: number
    upstream_5xx?: number
    refresh_retries?: number
    refresh_failures?: number
    head_fallbacks?: number
  }
  by_stage?: {
    resolve_p50_ms: number | null
    resolve_p95_ms: number | null
    hop_p50_ms: number | null
    hop_p95_ms: number | null
  }
  p50_ms?: number | null
  p95_ms?: number | null
  reverse_proxy?: {
    enabled: boolean
    running: boolean
    metrics?: {
      hijack_302_hits: number
      hijack_fallbacks: number
      playbackinfo_rewrites: number
      intranet_bypasses: number
      upstream_errors: number
    }
  }
  source?: 'playback_process' | 'local' | 'unreachable' | string
  error?: string
}

export interface Dl2SampleStrmResult {
  ok: boolean
  empty?: boolean
  strm_rel_path: string | null
  source?: 'manifest' | 'scan' | 'empty' | string
}

export async function runDl2PlaybackProbe(payload: Dl2PlaybackProbeIn): Promise<Dl2PlaybackProbeResult> {
  const { data } = await http.post<Dl2PlaybackProbeResult>('/dl2/probe', payload)
  return data
}

export async function fetchDl2ProbeSampleStrm(): Promise<Dl2SampleStrmResult> {
  const { data } = await http.get<Dl2SampleStrmResult>('/dl2/probe/sample-strm', {
    headers: { 'X-Silent-Toast': '1' },
  })
  return data
}

export async function fetchDl2DiagnosticHints(): Promise<{ ok: boolean; hints: Dl2DiagnosticHint[] }> {
  const { data } = await http.get<{ ok: boolean; hints: Dl2DiagnosticHint[] }>('/dl2/diagnostics-hints')
  return data
}

export async function fetchDl2ExtendedStats(): Promise<Dl2ExtendedStats> {
  const { data } = await http.get<Dl2ExtendedStats>('/dl2/stats')
  return data
}
