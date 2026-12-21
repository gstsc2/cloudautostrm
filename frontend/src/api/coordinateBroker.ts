import { http } from '@/api/http'

const base = '/coordinate-broker'
type MediaKind = 'emby' | 'jellyfin' | 'plex' | 'fnv'
type Rule = { from_prefix: string; to_prefix: string }
type State = 'exists' | 'confirmed_not_found' | 'transient_error' | 'unknown'
type Strm = { rel_path: string; exists: boolean | null; anchor: 'verified' | 'missing' | 'invalid' | 'skipped_drive' }
type Cloud = {
  account_id: number
  account_name: string
  drive_type: string
  full_path: string
  fid_present: boolean
  state: State
}

export interface CoordinateMappings {
  strm_root_dir: string
  strm_prefix_url: string
  strm_mode: string
  strm_layout: string
  dl2_strm_drives: string[]
  targets: { target_id: number; name: string; kind: MediaKind; path_prefix: string; strm_path_map: Rule[] }[]
  accounts: {
    account_id: number
    account_name: string
    drive_type: string
    strm_output_subdir: string
    scan_roots: string[]
    cache_roots: string[]
  }[]
}

export interface CoordinateTranslation {
  ok: boolean
  cloud: Cloud | null
  strm: Strm | null
  media: { target_id: number; kind: MediaKind; path: string; in_virtual_folder: boolean | null }[]
  confidence: 'anchor' | 'unique_exact_path' | 'ambiguous' | 'unmapped'
  reasons: string[]
}

export interface CoordinateProbeRequest {
  sample_size: number
  target_id: number | null
  strm_rel_paths: string[]
  check_media_server: boolean
  check_reverse_proxy: boolean
}

export interface CoordinateProbeReport {
  ok: boolean
  duration_ms: number
  budget_exhausted: boolean
  summary: Record<'ok' | 'warn' | 'fail', number>
  items: {
    strm_rel_path: string
    strm: Strm
    cloud: Cloud | null
    reverse_proxy: Record<'enabled' | 'rewrite_playback_info' | 'path_map_consistent', boolean | null>
    media: { state: State; item_found: boolean | null; matched_location: string | null; path?: string }
    verdict: 'ok' | 'warn' | 'fail'
    hints: string[]
  }[]
}

export interface CoordinateRecommendation {
  target_id: number
  supported: boolean
  fetched: boolean
  locations: string[]
  current_path_prefix: string
  current_strm_path_map: Rule[]
  recommended_path_prefix: string | null
  recommended_strm_path_map: Rule[]
  hit_ratio: number
  samples: { rel_dir: string; hit: boolean }[]
  reason: string
}

export async function fetchCoordinateMappings(signal?: AbortSignal) {
  return (await http.get<CoordinateMappings>(base + '/mappings', { signal })).data
}

export async function translateCoordinate(payload: {
  source: 'cloud' | 'strm' | 'media'
  path: string
  account_id?: number
  target_id?: number
  check_virtual_folders?: boolean
}, signal?: AbortSignal) {
  return (await http.post<CoordinateTranslation>(base + '/translate', payload, { signal })).data
}

export async function probeCoordinates(payload: CoordinateProbeRequest, signal?: AbortSignal) {
  return (await http.post<CoordinateProbeReport>(base + '/probe', payload, { signal, timeout: 30000 })).data
}

export async function fetchCoordinateRecommendation(id: number, signal?: AbortSignal) {
  const url = base + '/media-targets/' + id + '/virtual-folders/recommendation'
  return (await http.get<CoordinateRecommendation>(url, { signal })).data
}
