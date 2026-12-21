import { http } from '@/api/http'

export interface MusicSource {
  id: string
  account_id: number
  cloud_path: string
  subdir_name: string
  enabled: boolean
}

export interface MusicConfig {
  output_dir: string
  audio_extensions: string[]
  sync_lyrics: boolean
  sync_covers: boolean
  max_companion_size_mb: number
  delete_removed: boolean
  interval_hours: 0 | 1 | 6 | 12 | 24
  refresh_media_server: boolean
  media_server_target_id: number | null
  sources: MusicSource[]
}

interface MusicSummary {
  ok: boolean
  message: string
  strm: number
  lyrics: number
  covers: number
  skipped: number
  deleted: number
  errors: number
}

export interface MusicPreview extends MusicSummary { samples: string[] }
export interface MusicRun extends MusicSummary { finished_at: string }
export interface MusicStatus {
  running: boolean
  progress: { done: number; total: number; stopping: boolean } | null
  history: MusicRun[]
}

interface MusicOption { id: number; name: string; enabled: boolean }
export interface MusicSettings {
  config: MusicConfig
  enabled: boolean
  last_run: MusicRun | null
  accounts: (MusicOption & { drive_type: string })[]
  targets: (MusicOption & { kind: string })[]
}

const base = '/music-strm'
const options = (signal: AbortSignal) => ({ signal, headers: { 'X-Silent-Toast': '1' } })

export async function getMusicConfig(signal: AbortSignal) {
  return (await http.get<MusicSettings>(base + '/config', options(signal))).data
}
export async function saveMusicConfig(config: MusicConfig, signal: AbortSignal) {
  return (await http.put<{ config: MusicConfig }>(base + '/config', config, options(signal))).data.config
}
export async function previewMusic(config: MusicConfig, signal: AbortSignal) {
  return (await http.post<MusicPreview>(base + '/preview', config, { ...options(signal), timeout: 300000 })).data
}
export async function runMusic(signal: AbortSignal) {
  return (await http.post<{ job_id: string }>(base + '/run', null, options(signal))).data
}
export async function getMusicStatus(signal: AbortSignal) {
  return (await http.get<MusicStatus>(base + '/status', options(signal))).data
}
export async function cancelMusic(signal: AbortSignal) {
  return (await http.post<{ cancelled: boolean }>(base + '/cancel', null, options(signal))).data
}
