import { useQuery } from '@tanstack/vue-query'
import { computed, type Ref } from 'vue'
import { fetchDoubanCategories, fetchDoubanList, fetchTmdbDiscover, searchTMDB } from '@/api/media'

export function useMediaDiscoverQuery(enabled: () => boolean = () => true) {
  return useQuery({
    queryKey: ['media', 'douban-categories'],
    queryFn: () => fetchDoubanCategories(),
    enabled,
  })
}

export function useDoubanListQuery(
  mainCategory: Ref<string>,
  subCategory: Ref<string>,
  start: Ref<number>,
  limit?: number,
  extraEnabled: () => boolean = () => true,
) {
  return useQuery({
    queryKey: computed(() => ['media', 'douban-list', mainCategory.value, subCategory.value, start.value, limit ?? 20]),
    queryFn: () =>
      fetchDoubanList({
        main_category: mainCategory.value,
        sub_category: subCategory.value || undefined,
        start: start.value,
        limit: limit ?? 20,
      }),
    enabled: computed(() => extraEnabled() && mainCategory.value.length > 0),
  })
}

export function useTmdbSearchQuery(
  q: Ref<string>,
  type: Ref<string>,
  page: Ref<number>,
) {
  return useQuery({
    queryKey: computed(() => ['media', 'tmdb-search', q.value, type.value, page.value]),
    queryFn: () =>
      searchTMDB({ q: q.value, type: (type.value as any) || 'multi', page: page.value }),
    enabled: computed(() => q.value.trim().length > 0),
  })
}

export type TmdbDiscoverFilterRef = Ref<{
  yearFrom?: number | null
  yearTo?: number | null
  language?: string | null
  genres?: number[]
  genreMode?: 'any' | 'all'
  minVote?: number | null
}>

export function useTmdbDiscoverQuery(
  type: Ref<'movie' | 'tv'>,
  kind: Ref<'popular' | 'top_rated' | 'upcoming'>,
  page: Ref<number>,
  enabled: Ref<boolean>,
  filters?: TmdbDiscoverFilterRef,
) {
  return useQuery({
    queryKey: computed(() => [
      'media',
      'tmdb-discover',
      type.value,
      kind.value,
      page.value,
      filters?.value?.yearFrom ?? null,
      filters?.value?.yearTo ?? null,
      filters?.value?.language ?? null,
      (filters?.value?.genres || []).join(','),
      filters?.value?.genreMode ?? 'any',
      filters?.value?.minVote ?? null,
    ]),
    queryFn: () => {
      const f = filters?.value
      return fetchTmdbDiscover({
        type: type.value,
        kind: kind.value,
        page: page.value,
        year_from: f?.yearFrom ?? null,
        year_to: f?.yearTo ?? null,
        language: f?.language || null,
        genres: f?.genres?.length ? f.genres.join(',') : null,
        genre_mode: f?.genreMode || 'any',
        min_vote: f?.minVote && f.minVote > 0 ? f.minVote : null,
      })
    },
    enabled,
  })
}
