import { http } from '@/api/http'
import type { LoginResponse } from '@/types/auth'

export type SetupStatusResponse = {
  initialized: boolean
  setup_token_required?: boolean
}

export async function getSetupStatus() {
  const { data } = await http.get<SetupStatusResponse>('/setup/status')
  return data
}

export async function initAdmin(
  payload: { username: string; password: string; email?: string },
  setupToken?: string,
) {
  const headers: Record<string, string> = {}
  if (setupToken && setupToken.trim()) {
    headers['X-Setup-Token'] = setupToken.trim()
  }
  const { data } = await http.post<LoginResponse>('/setup/admin', payload, { headers })
  return data
}

