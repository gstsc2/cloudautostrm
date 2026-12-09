import axios from 'axios'
import { http } from '@/api/http'
import type { DramaQualityPolicyConfig, SaveRuleConfig } from '@/types/systemSettings'

export interface LoginBackgroundItem {
  url: string
  title: string
  year: string
  rating: number | null
  source: string
}

export interface LoginBackgroundConfig {
  mode: 'douban' | 'custom_url' | 'solid'
  douban_category: 'movie_hot' | 'movie_top' | 'movie_latest' | 'tv_drama'
  custom_urls: string[]
  blur_px: number
  overlay_opacity: number
  rotate_seconds: number
}

export interface LoginBackgroundPublic {
  mode: 'douban' | 'custom_url' | 'solid'
  douban_category: 'movie_hot' | 'movie_top' | 'movie_latest' | 'tv_drama'
  blur_px: number
  overlay_opacity: number
  rotate_seconds: number
  items: LoginBackgroundItem[]
  notice?: string | null
}

export async function fetchSaveRuleConfig() {
  const { data } = await http.get<SaveRuleConfig>('/system-settings/save-rules')
  return data
}

export async function patchSaveRuleConfig(payload: { enable_skip_transferred_history?: boolean | null }) {
  const { data } = await http.patch<SaveRuleConfig>('/system-settings/save-rules', payload)
  return data
}

export async function fetchPublicLoginBackground() {
  const { data } = await axios.get<LoginBackgroundPublic>('/api/auth/login-background', {
    timeout: 8000,
  })
  return data
}

export async function fetchLoginBackgroundConfig() {
  const { data } = await http.get<LoginBackgroundConfig>('/system-settings/login-background')
  return data
}

export async function updateLoginBackgroundConfig(payload: Partial<LoginBackgroundConfig>) {
  const { data } = await http.put<LoginBackgroundConfig>('/system-settings/login-background', payload)
  return data
}

export async function previewLoginBackground(refresh = false) {
  const { data } = await http.get<LoginBackgroundPublic>('/system-settings/login-background/preview', {
    params: refresh ? { refresh: true } : undefined,
  })
  return data
}

export async function fetchDramaQualityPolicy() {
  const { data } = await http.get<DramaQualityPolicyConfig>('/settings/drama-quality-policy')
  return data
}

export async function updateDramaQualityPolicy(payload: DramaQualityPolicyConfig) {
  const { data } = await http.put<DramaQualityPolicyConfig>('/settings/drama-quality-policy', payload)
  return data
}
