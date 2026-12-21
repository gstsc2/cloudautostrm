import type { TmdbEpisodeGroupsOut } from '@/types/monitorOrganize'
import { http } from '@/api/http'
import type { TMDBConfig } from '@/types/tmdb'

export async function fetchTMDBConfig() {
  const response = await http.get<TMDBConfig>('/tmdb/config')
  return response.data
}

export interface TMDBConnectivityTestResult {
  ok: boolean
  latency_ms: number
  message: string
  source: 'draft' | 'saved' | string
}

export async function testTMDBConnectivity(payload?: { api_key?: string | null }) {
  const response = await http.post<TMDBConnectivityTestResult>('/tmdb/test', payload || {}, {
    headers: { 'X-Silent-Toast': '1' },
  })
  return response.data
}

export async function patchTMDBConfig(payload: {
  api_key?: string | null
  language?: string | null
  poster_language?: string | null
  disable_guessit_tmdb_fallback_rename?: boolean | null
  append_folder_tmdb_id?: boolean | null
  guessit_tmdb_tv_rename_template?: string | null
  guessit_tmdb_movie_rename_template?: string | null
}) {
  const response = await http.patch<TMDBConfig>('/tmdb/config', payload)
  return response.data
}

export type EpisodeOrderMode = 'aired' | 'dvd' | 'absolute' | 'episode_group'
export interface EpisodeOrder {
  episode_order_mode: EpisodeOrderMode
  tmdb_episode_group_id: string | null
}

export function episodeOrder(source?: Partial<EpisodeOrder> & { episode_group_id?: string | null }): EpisodeOrder {
  const id = source?.tmdb_episode_group_id ?? source?.episode_group_id
  const mode = source?.episode_order_mode ?? (id ? 'episode_group' : 'aired')
  return {
    episode_order_mode: mode === 'episode_group' && !id ? 'aired' : mode,
    tmdb_episode_group_id: mode === 'episode_group' && id ? id : null,
  }
}

const groupHeaders = { 'X-Silent-Toast': '1' }

export async function fetchTmdbEpisodeGroups(tmdbId: number, signal?: AbortSignal) {
  const { data } = await http.get<TmdbEpisodeGroupsOut & { error?: string }>(
    `/tmdb/tv/${tmdbId}/episode-groups`, { signal, headers: groupHeaders },
  )
  return data
}

interface EpisodeGroupSeason {
  season_number: number
  episode_count: number
}

export async function fetchTmdbEpisodeGroupDetail(groupId: string, signal?: AbortSignal, tmdbId?: number) {
  const { data } = await http.get<{ seasons?: EpisodeGroupSeason[]; distribution?: string; error?: string }>(
    `/tmdb/episode-groups/${encodeURIComponent(groupId)}`,
    { signal, headers: groupHeaders, params: tmdbId ? { tmdb_id: tmdbId } : undefined },
  )
  return data
}
