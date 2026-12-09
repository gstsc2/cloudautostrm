import { http } from '@/api/http'

export type HealthOut = {
  status: 'ok' | 'degraded'
  db_connected: boolean
  time: string
  version?: string
  build_sha?: string | null
  build_tag?: string | null
  github_repo?: string | null
  github_url?: string | null
  telegram_group_url?: string | null
  telegram_group_handle?: string | null
}

export type VersionCheckOut = {
  ok: boolean
  status: 'up_to_date' | 'update_available' | 'no_release' | 'error'
  current_version: string
  latest_version: string | null
  has_update: boolean
  github_repo: string
  github_url: string
  release_url: string
  release_name: string | null
  release_notes: string | null
  published_at: string | null
  checked_at: string
  cached: boolean
  error: string | null
  message: string
}

export async function getHealth() {
  const res = await http.get<HealthOut>('/health', { headers: { 'X-Silent-Toast': '1' } })
  return res.data
}

export async function checkLatestVersion(refresh = false) {
  const res = await http.get<VersionCheckOut>('/health/version-check', {
    params: refresh ? { refresh: true } : undefined,
    timeout: 15000,
    headers: { 'X-Silent-Toast': '1' },
  })
  return res.data
}

