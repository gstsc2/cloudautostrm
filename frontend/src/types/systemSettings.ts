export type SaveRuleConfig = {
  enable_skip_transferred_history: boolean
}

export type DramaQualityPolicyScope = 'all' | 'tv_only' | 'movie_only' | 'custom'
export type DramaQualityPolicyMode = 'fast' | 'wait_quality' | 'upgrade' | 'wait_then_upgrade'
export type DramaQualityLevel = '720p' | '1080p' | '4k'
export type DramaQualityHdrPreference = 'any' | 'prefer_hdr_dv' | 'exclude_dv_only'
export type DramaQualityOldFileAction = 'recycle' | 'keep'
export type DramaQualityProfileKey = 'tv' | 'movie' | 'anime' | 'variety'

export type DramaQualityProfileConfig = {
  enabled: boolean
  mode: DramaQualityPolicyMode
  target_quality: DramaQualityLevel
  wait_max_hours: number
  wait_cutoff_time: string
  cutoff_quality: DramaQualityLevel
}

export type DramaQualityDefaultsConfig = {
  mode: DramaQualityPolicyMode
  target_quality: DramaQualityLevel
  wait_max_hours: number
  wait_cutoff_time: string
  cutoff_quality: DramaQualityLevel
  hdr_preference: DramaQualityHdrPreference
  block_cam_ts: boolean
  upgrade_recent_days: number
  upgrade_min_size_ratio: number
  upgrade_min_bytes_mb: {
    '4k_tv': number
    '4k_movie': number
    '1080p_tv': number
    '1080p_movie': number
  }
  max_file_size_gb: {
    tv: number
    movie: number
  }
  upgrade_cooldown_hours: number
  old_file_action: DramaQualityOldFileAction
}

export type DramaQualityPolicyConfig = {
  enabled: boolean
  scope: DramaQualityPolicyScope
  defaults: DramaQualityDefaultsConfig
  profiles: Record<DramaQualityProfileKey, DramaQualityProfileConfig>
}
