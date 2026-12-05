import { http } from '@/api/http'
import type { ActiveWriteLease } from '@/types/dashboard'

export interface DiagnosticLogSource {
  name: string
  rel_path: string
  size_bytes: number
  updated_at: string
  is_diagnostic: boolean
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
}

export async function fetchDiagnosticStatus(): Promise<DiagnosticStatus> {
  const { data } = await http.get<DiagnosticStatus>('/diagnostics/status')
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
