export type OpenListConfig = {
  url?: string | null
  has_token: boolean
  fallback_mappings?: Record<string, string>
  fallback_pro_licensed?: boolean
}

export type OpenListEscapeHatchTestIn = {
  url?: string | null
  token?: string | null
  fallback_mappings?: Record<string, string> | null
}

export type OpenListMappingTestResult = {
  key: string
  mount_path: string
  ok: boolean
  entry_count: number
  message: string
}

export type OpenListEscapeHatchTestOut = {
  ok: boolean
  root_ok: boolean
  message: string
  mappings: OpenListMappingTestResult[]
}
