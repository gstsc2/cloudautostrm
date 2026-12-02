<script setup lang="ts">
import { ref, computed, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Search, Plus, Pencil, Film, Loader2, Star, Check, SlidersHorizontal, RotateCcw } from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Badge } from '@/components/ui/badge'
import { useMediaDiscoverQuery, useDoubanListQuery, useTmdbDiscoverQuery, useTmdbSearchQuery } from '@/hooks/queries/media'
import { useToast } from '@/composables/useToast'
import { resolveDoubanDramaPreset } from '@/utils/dramaTmdbMatcher'
import type { DramaTaskPreset } from '@/types/dramaLauncher'
import type { DoubanCategory, DoubanListItem, TMDBBrief } from '@/types/media'

const emit = defineEmits<{
  'add-task': [payload: DramaTaskPreset]
}>()

const props = defineProps<{ initialQuery?: string; trackedKeys?: Set<string> }>()

const TMDB_IMAGE_BASE = 'https://image.tmdb.org/t/p/w342'
const { toast } = useToast()
const route = useRoute()
const router = useRouter()

// F-064c-2: TMDB 榜单筛选常量（年份 / 语言 / 类型片 / 最低评分）
const CURRENT_YEAR = new Date().getFullYear()
const YEAR_OPTIONS = Array.from({ length: CURRENT_YEAR - 1969 }, (_, i) => CURRENT_YEAR - i)
const LANGUAGE_OPTIONS = [
  { key: '', label: '全部语言' },
  { key: 'zh', label: '中文' },
  { key: 'en', label: '英语' },
  { key: 'ja', label: '日语' },
  { key: 'ko', label: '韩语' },
]
const MOVIE_GENRES = [
  { id: 28, name: '动作' }, { id: 12, name: '冒险' }, { id: 16, name: '动画' },
  { id: 35, name: '喜剧' }, { id: 80, name: '犯罪' }, { id: 99, name: '纪录' },
  { id: 18, name: '剧情' }, { id: 14, name: '奇幻' }, { id: 27, name: '恐怖' },
  { id: 9648, name: '悬疑' }, { id: 10749, name: '爱情' }, { id: 878, name: '科幻' },
  { id: 53, name: '惊悚' }, { id: 10752, name: '战争' },
]
const TV_GENRES = [
  { id: 10759, name: '动作冒险' }, { id: 16, name: '动画' }, { id: 35, name: '喜剧' },
  { id: 80, name: '犯罪' }, { id: 99, name: '纪录' }, { id: 18, name: '剧情' },
  { id: 9648, name: '悬疑' }, { id: 10765, name: '科幻奇幻' }, { id: 10764, name: '真人秀' },
  { id: 10768, name: '战争政治' },
]

// View mode: douban browse or tmdb search (sync initial tab from URL query)
const viewMode = ref<'douban' | 'tmdb'>(route.query.tab === 'tmdb' ? 'tmdb' : 'douban')

// Douban state
const mainCategory = ref('')
const subCategory = ref('')
const doubanStart = ref(0)
const PAGE_LIMIT = 20

// TMDB search & discover state (F-064c-1 / F-064c-2)
const searchInput = ref('')
const searchQuery = ref('')
const searchType = ref('multi')
const searchPage = ref(1)

type TmdbDiscoverPresetKey = 'movie_popular' | 'tv_popular' | 'top_rated' | 'upcoming'
const TMDB_DISCOVER_PRESETS: Array<{ key: TmdbDiscoverPresetKey; label: string; type: 'movie' | 'tv'; kind: 'popular' | 'top_rated' | 'upcoming' }> = [
  { key: 'movie_popular', label: '热门电影', type: 'movie', kind: 'popular' },
  { key: 'tv_popular', label: '热门剧集', type: 'tv', kind: 'popular' },
  { key: 'top_rated', label: '高分榜', type: 'movie', kind: 'top_rated' },
  { key: 'upcoming', label: '即将上映', type: 'movie', kind: 'upcoming' },
]
const initPreset = String(route.query.preset || '') as TmdbDiscoverPresetKey
const tmdbPresetKey = ref<TmdbDiscoverPresetKey>(
  TMDB_DISCOVER_PRESETS.some((p) => p.key === initPreset) ? initPreset : 'movie_popular',
)
const tmdbDiscoverPage = ref(1)
const filterOpen = ref(false)
const tmdbFilters = ref<{
  yearFrom: number | null
  yearTo: number | null
  language: string | null
  genres: number[]
  genreMode: 'any' | 'all'
  minVote: number | null
}>({
  yearFrom: route.query.yf ? Number(route.query.yf) || null : null,
  yearTo: route.query.yt ? Number(route.query.yt) || null : null,
  language: route.query.lang ? String(route.query.lang) : null,
  genres: route.query.g ? String(route.query.g).split(',').map((s) => Number(s)).filter((n) => n > 0) : [],
  genreMode: route.query.gm === 'all' ? 'all' : 'any',
  minVote: route.query.mv ? Number(route.query.mv) || null : null,
})

const activeTmdbPreset = computed(() => TMDB_DISCOVER_PRESETS.find((p) => p.key === tmdbPresetKey.value) || TMDB_DISCOVER_PRESETS[0])
const tmdbDiscoverType = computed<'movie' | 'tv'>(() => activeTmdbPreset.value.type)
const tmdbDiscoverKind = computed<'popular' | 'top_rated' | 'upcoming'>(() => activeTmdbPreset.value.kind)
const isUpcomingDisabled = computed(() => tmdbDiscoverKind.value === 'upcoming')
const activeGenreList = computed(() => (tmdbDiscoverType.value === 'tv' ? TV_GENRES : MOVIE_GENRES))
const activeFilterCount = computed(() => {
  const f = tmdbFilters.value
  let count = 0
  if (!isUpcomingDisabled.value && (f.yearFrom || f.yearTo)) count++
  if (f.language) count++
  if (!isUpcomingDisabled.value && f.genres.length) count++
  if (!isUpcomingDisabled.value && f.minVote && f.minVote > 0) count++
  return count
})

function syncFiltersToUrl() {
  const f = tmdbFilters.value
  const q: Record<string, string> = {}
  if (viewMode.value === 'tmdb') q.tab = 'tmdb'
  if (tmdbPresetKey.value !== 'movie_popular') q.preset = tmdbPresetKey.value
  if (f.yearFrom) q.yf = String(f.yearFrom)
  if (f.yearTo) q.yt = String(f.yearTo)
  if (f.language) q.lang = f.language
  if (f.genres.length) q.g = f.genres.join(',')
  if (f.genreMode === 'all') q.gm = 'all'
  if (f.minVote && f.minVote > 0) q.mv = String(f.minVote)
  if (searchQuery.value.trim()) q.q = searchQuery.value.trim()
  router.replace({ query: q }).catch(() => {})
}

function toggleGenre(id: number) {
  if (isUpcomingDisabled.value) return
  const set = new Set(tmdbFilters.value.genres)
  if (set.has(id)) set.delete(id)
  else set.add(id)
  tmdbFilters.value = { ...tmdbFilters.value, genres: Array.from(set) }
  tmdbDiscoverPage.value = 1
  syncFiltersToUrl()
}

function updateFilterField<K extends keyof typeof tmdbFilters.value>(key: K, val: (typeof tmdbFilters.value)[K]) {
  tmdbFilters.value = { ...tmdbFilters.value, [key]: val }
  tmdbDiscoverPage.value = 1
  syncFiltersToUrl()
}

function clearTmdbFilters() {
  tmdbFilters.value = { yearFrom: null, yearTo: null, language: null, genres: [], genreMode: 'any', minVote: null }
  tmdbDiscoverPage.value = 1
  syncFiltersToUrl()
}

const isTmdbSearchMode = computed(() => searchQuery.value.trim().length > 0)
const tmdbDiscoverEnabled = computed(() => viewMode.value === 'tmdb' && !isTmdbSearchMode.value)

// Queries
const { data: categoriesData, isLoading: categoriesLoading } = useMediaDiscoverQuery()
const { data: doubanData, isLoading: doubanLoading, isFetching: doubanFetching } = useDoubanListQuery(
  mainCategory,
  subCategory,
  doubanStart,
  PAGE_LIMIT,
)
const { data: tmdbSearchData, isLoading: tmdbSearchLoading, isFetching: tmdbSearchFetching } = useTmdbSearchQuery(
  searchQuery,
  searchType,
  searchPage,
)
const { data: tmdbDiscoverData, isLoading: tmdbDiscoverLoading, isFetching: tmdbDiscoverFetching } = useTmdbDiscoverQuery(
  tmdbDiscoverType,
  tmdbDiscoverKind,
  tmdbDiscoverPage,
  tmdbDiscoverEnabled,
  tmdbFilters,
)

const categories = computed<DoubanCategory[]>(() => categoriesData.value?.categories || [])
const currentCategory = computed(() => categories.value.find((c) => c.key === mainCategory.value) || null)
const subOptions = computed(() => currentCategory.value?.subs || [])

const doubanItems = computed<DoubanListItem[]>(() => doubanData.value?.items || [])
const doubanTotal = computed(() => doubanData.value?.total || 0)
const doubanTmdbConfigured = computed(() => Boolean(doubanData.value?.tmdb_configured))

const activeTmdbData = computed(() => (isTmdbSearchMode.value ? tmdbSearchData.value : tmdbDiscoverData.value))
const tmdbItems = computed<TMDBBrief[]>(() => activeTmdbData.value?.items || [])
const tmdbConfigured = computed(() => activeTmdbData.value?.configured !== false)
const tmdbTotalPages = computed(() => activeTmdbData.value?.total_pages || 0)
const tmdbLoading = computed(() => (isTmdbSearchMode.value ? tmdbSearchLoading.value : tmdbDiscoverLoading.value))
const tmdbFetching = computed(() => (isTmdbSearchMode.value ? tmdbSearchFetching.value : tmdbDiscoverFetching.value))
const currentTmdbPage = computed(() => (isTmdbSearchMode.value ? searchPage.value : tmdbDiscoverPage.value))
const resolvingDoubanId = ref('')

// Auto-select first category
watch(categories, (cats) => {
  if (cats.length > 0 && !mainCategory.value) {
    mainCategory.value = cats[0].key
  }
}, { immediate: true })

// Prefill search from an external initial query (e.g. handed off from home page)
watch(() => props.initialQuery, (q) => {
  const value = String(q || '').trim()
  if (!value) return
  searchInput.value = value
  searchQuery.value = value
  searchPage.value = 1
  viewMode.value = 'tmdb'
}, { immediate: true })

function selectMainCategory(key: string) {
  mainCategory.value = key
  subCategory.value = ''
  doubanStart.value = 0
}

function selectSubCategory(key: string) {
  subCategory.value = key
  doubanStart.value = 0
}

function doubanNextPage() {
  doubanStart.value += PAGE_LIMIT
}

function doubanPrevPage() {
  doubanStart.value = Math.max(0, doubanStart.value - PAGE_LIMIT)
}

function doSearch() {
  const q = searchInput.value.trim()
  if (!q) {
    searchQuery.value = ''
    return
  }
  searchQuery.value = q
  searchPage.value = 1
  viewMode.value = 'tmdb'
}

function clearTmdbSearch() {
  searchInput.value = ''
  searchQuery.value = ''
  searchPage.value = 1
}

function selectTmdbPreset(key: TmdbDiscoverPresetKey) {
  tmdbPresetKey.value = key
  tmdbDiscoverPage.value = 1
  if (searchQuery.value) {
    searchInput.value = ''
    searchQuery.value = ''
  }
}

function tmdbNextPage() {
  if (isTmdbSearchMode.value) {
    if (searchPage.value < tmdbTotalPages.value) searchPage.value++
  } else {
    if (tmdbDiscoverPage.value < tmdbTotalPages.value) tmdbDiscoverPage.value++
  }
}

function tmdbPrevPage() {
  if (isTmdbSearchMode.value) {
    if (searchPage.value > 1) searchPage.value--
  } else {
    if (tmdbDiscoverPage.value > 1) tmdbDiscoverPage.value--
  }
}

function switchToDouban() {
  viewMode.value = 'douban'
}

function switchToTmdb() {
  viewMode.value = 'tmdb'
}

// Poster helpers
function bestDoubanPoster(item: DoubanListItem) {
  const url = String(item.pic?.normal || '').trim()
  if (!url) return ''
  if (!/^https?:\/\//i.test(url)) return url
  return `/api/media/proxy-image?url=${encodeURIComponent(url)}`
}

function tmdbPoster(path?: string | null) {
  if (!path) return ''
  return `${TMDB_IMAGE_BASE}${path}`
}

function bestTmdbTitle(item: TMDBBrief) {
  return item.media_type === 'movie'
    ? (item.title || item.original_title || '')
    : (item.name || item.original_name || '')
}

function tmdbYear(item: TMDBBrief) {
  const date = item.media_type === 'movie' ? item.release_date : item.first_air_date
  return String(date || '').substring(0, 4)
}

// One-click add task
async function handleAddFromDouban(item: DoubanListItem) {
  // If the item has tmdb data attached
  if (item.tmdb?.id) {
    const mt = String(item.tmdb.media_type || 'tv').toLowerCase()
    emit('add-task', {
      tmdb_id: Number(item.tmdb.id),
      tmdb_media_type: (mt === 'movie' ? 'movie' : 'tv') as 'movie' | 'tv',
      taskname: item.title || '',
      open_tmdb_search: false,
      tmdb_search_query: '',
      tmdb_search_reason: null,
    })
    return
  }
  const mediaType = String(currentCategory.value?.media_type || 'tv').toLowerCase() === 'movie' ? 'movie' : 'tv'
  const itemId = String(item.id || '')
  resolvingDoubanId.value = itemId
  try {
    const result = await resolveDoubanDramaPreset({ item, mediaType })
    if (result.resolved) {
      emit('add-task', result.resolved)
      return
    }
    if (result.manualSearch) {
      if (!result.configured) {
        toast.info('TMDB 未配置', { description: '已打开追剧任务抽屉，你仍可先保存任务，后续再补 TMDB 关联。' })
      }
      emit('add-task', result.manualSearch)
      return
    }
    emit('add-task', {
      taskname: item.title || '',
      tmdb_id: null,
      tmdb_media_type: mediaType,
      open_tmdb_search: doubanTmdbConfigured.value,
      tmdb_search_query: item.title || '',
      tmdb_search_reason: 'no-match',
    })
  } catch (e: any) {
    toast.error(e?.message || 'TMDB 自动识别失败')
    emit('add-task', {
      taskname: item.title || '',
      tmdb_id: null,
      tmdb_media_type: mediaType,
      open_tmdb_search: doubanTmdbConfigured.value,
      tmdb_search_query: item.title || '',
      tmdb_search_reason: doubanTmdbConfigured.value ? 'ambiguous' : 'not-configured',
    })
  } finally {
    if (resolvingDoubanId.value === itemId) resolvingDoubanId.value = ''
  }
}

function handleAddFromTmdb(item: TMDBBrief) {
  const mt = String(item.media_type || '').toLowerCase()
  if (mt !== 'movie' && mt !== 'tv') return
  emit('add-task', {
    tmdb_id: Number(item.id) || 0,
    tmdb_media_type: mt as 'movie' | 'tv',
    taskname: bestTmdbTitle(item),
    open_tmdb_search: false,
    tmdb_search_query: '',
    tmdb_search_reason: null,
  })
}

// Whether an item already has a drama task (for edit vs add button state)
function doubanTracked(item: DoubanListItem): boolean {
  const id = Number(item.tmdb?.id) || 0
  if (!id) return false
  const mt = String(item.tmdb?.media_type || 'tv').toLowerCase()
  return props.trackedKeys?.has(`${mt}:${id}`) ?? false
}

function tmdbTracked(item: TMDBBrief): boolean {
  const id = Number(item.id) || 0
  if (!id) return false
  const mt = String(item.media_type || '').toLowerCase()
  if (mt !== 'movie' && mt !== 'tv') return false
  return props.trackedKeys?.has(`${mt}:${id}`) ?? false
}
</script>

<template>
  <div class="space-y-5">
    <!-- Top search + view switcher bar -->
    <div class="glass-panel flex flex-col gap-3 p-4 sm:flex-row sm:items-center sm:justify-between">
      <div class="flex flex-1 items-center gap-2.5 max-w-xl">
        <div class="relative flex-1">
          <Search class="pointer-events-none absolute left-3.5 top-1/2 h-4 w-4 -translate-y-1/2 text-[hsl(var(--muted-foreground))]" />
          <Input
            v-model="searchInput"
            placeholder="搜索影视（TMDB）..."
            class="pl-10"
            @keydown.enter="doSearch"
          />
        </div>
        <Button size="sm" class="h-10 px-5" @click="doSearch" :disabled="!searchInput.trim()">
          搜索
        </Button>
      </div>

      <!-- Segmented mode toggle -->
      <div class="mp-tabs self-start sm:self-auto">
        <button
          type="button"
          class="mp-tab"
          :class="{ 'mp-tab--active': viewMode === 'douban' }"
          @click="switchToDouban"
        >
          豆瓣榜单
        </button>
        <button
          type="button"
          class="mp-tab"
          :class="{ 'mp-tab--active': viewMode === 'tmdb' }"
          @click="switchToTmdb"
        >
          TMDB 榜单
        </button>
      </div>
    </div>

    <!-- Douban browse mode -->
    <div v-if="viewMode === 'douban'" class="space-y-4">
      <!-- Category tabs -->
      <div v-if="categoriesLoading" class="flex gap-2">
        <div v-for="i in 5" :key="i" class="h-9 w-20 animate-pulse rounded-xl bg-[hsl(var(--muted))]" />
      </div>
      <div v-else class="flex flex-wrap items-center gap-2">
        <button
          v-for="cat in categories"
          :key="cat.key"
          type="button"
          class="filter-pill px-4 py-1.5 text-xs"
          :class="{ 'filter-pill--active': mainCategory === cat.key }"
          @click="selectMainCategory(cat.key)"
        >
          {{ cat.label }}
        </button>
      </div>

      <!-- Sub categories -->
      <div v-if="subOptions.length > 0" class="flex flex-wrap gap-1.5">
        <Badge
          v-for="sub in subOptions"
          :key="sub.key"
          class="cursor-pointer select-none px-3 py-1"
          :variant="subCategory === sub.key ? 'default' : 'outline'"
          @click="selectSubCategory(sub.key === subCategory ? '' : sub.key)"
        >
          {{ sub.label }}
        </Badge>
      </div>

      <!-- Loading indicator -->
      <div v-if="doubanLoading && !doubanItems.length" class="grid grid-cols-2 gap-4 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5 xl:grid-cols-6">
        <div v-for="i in 12" :key="i" class="space-y-2.5">
          <div class="aspect-[2/3] animate-pulse rounded-2xl bg-[hsl(var(--muted))]" />
          <div class="h-4 w-3/4 animate-pulse rounded bg-[hsl(var(--muted))]" />
        </div>
      </div>

      <!-- Douban item poster wall -->
      <div v-else class="grid grid-cols-2 gap-4 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5 xl:grid-cols-6">
        <div
          v-for="item in doubanItems"
          :key="item.id"
          class="mp-poster-card group"
        >
          <!-- Poster -->
          <div class="relative aspect-[2/3] overflow-hidden bg-[hsl(var(--muted))]">
            <img
              v-if="bestDoubanPoster(item)"
              :src="bestDoubanPoster(item)"
              :alt="item.title"
              class="h-full w-full object-cover transition-transform duration-500 ease-out group-hover:scale-108"
              loading="lazy"
            />
            <div v-else class="flex h-full items-center justify-center">
              <Film class="h-8 w-8 text-[hsl(var(--muted-foreground)/0.4)]" />
            </div>

            <!-- Floating rating badge -->
            <div
              v-if="item.rating?.value"
              class="absolute top-2 left-2 inline-flex items-center gap-1 rounded-full border border-white/15 bg-black/44 px-2 py-0.5 text-[11px] font-bold text-amber-400 backdrop-blur-md"
            >
              <Star class="h-3 w-3 fill-amber-400 text-amber-400" />
              <span>{{ item.rating.value }}</span>
            </div>

            <!-- Tracked check -->
            <div
              v-if="doubanTracked(item)"
              class="absolute top-2 right-2 inline-flex h-6 w-6 items-center justify-center rounded-full bg-emerald-500/90 text-white shadow-md"
              title="已追剧"
            >
              <Check class="h-3.5 w-3.5" />
            </div>

            <!-- Poster-bleed frosted glass bar + solid high-contrast CTA -->
            <div class="absolute inset-x-0 bottom-0 flex items-end bg-gradient-to-t from-black/58 via-black/16 to-transparent p-2 opacity-0 transition-opacity duration-200 group-hover:opacity-100 [@media(hover:none)]:opacity-100">
              <div class="glass-poster-bar w-full rounded-[14px] p-1.5">
                <button
                  type="button"
                  class="glass-cta-solid inline-flex h-8 w-full items-center justify-center gap-1.5 rounded-full px-3 text-xs font-semibold transition active:scale-[0.98] disabled:opacity-60 cursor-pointer"
                  :disabled="resolvingDoubanId === String(item.id || '')"
                  @click.stop="handleAddFromDouban(item)"
                >
                  <Loader2 v-if="resolvingDoubanId === String(item.id || '')" class="h-3.5 w-3.5 animate-spin" />
                  <component v-else :is="doubanTracked(item) ? Pencil : Plus" class="h-3.5 w-3.5" />
                  {{ resolvingDoubanId === String(item.id || '') ? '识别中' : (doubanTracked(item) ? '编辑任务' : '一键追剧') }}
                </button>
              </div>
            </div>
          </div>
          <!-- Info -->
          <div class="flex flex-col gap-0.5 p-2.5">
            <p class="truncate text-sm font-semibold text-[hsl(var(--foreground))]" :title="item.title">{{ item.title }}</p>
            <div class="flex items-center justify-between text-xs text-[hsl(var(--muted-foreground))]">
              <span>{{ item.year || '热映中' }}</span>
              <span v-if="doubanTracked(item)" class="text-[11px] font-medium text-emerald-500">已追剧</span>
            </div>
          </div>
        </div>
      </div>

      <!-- Fetching overlay -->
      <div v-if="doubanFetching && doubanItems.length" class="flex items-center gap-2 text-xs text-[hsl(var(--muted-foreground))]">
        <Loader2 class="h-3.5 w-3.5 animate-spin text-[hsl(var(--primary))]" />
        正在加载更多...
      </div>

      <!-- Pagination -->
      <div v-if="doubanItems.length" class="glass-panel flex items-center justify-between px-4 py-3">
        <Button size="sm" variant="outline" :disabled="doubanStart === 0" @click="doubanPrevPage">
          上一页
        </Button>
        <span class="text-xs font-medium tabular-nums text-[hsl(var(--muted-foreground))]">
          {{ doubanStart + 1 }} – {{ Math.min(doubanStart + PAGE_LIMIT, doubanTotal) }} / {{ doubanTotal }}
        </span>
        <Button size="sm" variant="outline" :disabled="doubanStart + PAGE_LIMIT >= doubanTotal" @click="doubanNextPage">
          下一页
        </Button>
      </div>
    </div>

    <!-- TMDB discover / search mode (F-064c-1) -->
    <div v-if="viewMode === 'tmdb'" class="space-y-4">
      <!-- TMDB preset pills + active search banner -->
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex flex-wrap items-center gap-2">
          <button
            v-for="preset in TMDB_DISCOVER_PRESETS"
            :key="preset.key"
            type="button"
            class="filter-pill px-4 py-1.5 text-xs"
            :class="{ 'filter-pill--active': !isTmdbSearchMode && tmdbPresetKey === preset.key }"
            @click="selectTmdbPreset(preset.key)"
          >
            {{ preset.label }}
          </button>
        </div>
        <div v-if="isTmdbSearchMode" class="flex items-center gap-2 text-xs text-[hsl(var(--muted-foreground))]">
          <span>搜索「<b class="text-[hsl(var(--foreground))]">{{ searchQuery }}</b>」</span>
          <Button size="sm" variant="outline" class="h-7 px-2.5 text-xs" @click="clearTmdbSearch">返回 TMDB 榜单</Button>
        </div>
        <div v-else class="flex items-center gap-2">
          <button
            v-if="activeFilterCount > 0"
            type="button"
            class="inline-flex items-center gap-1 rounded-full border border-[hsl(var(--border))] px-2.5 py-1 text-xs text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
            @click="clearTmdbFilters"
          >
            <RotateCcw class="h-3 w-3" />
            清除筛选
          </button>
          <button
            type="button"
            class="inline-flex items-center gap-1.5 rounded-full border px-3 py-1.5 text-xs font-medium transition cursor-pointer"
            :class="filterOpen || activeFilterCount > 0
              ? 'border-[hsl(var(--primary)/0.5)] bg-[hsl(var(--primary)/0.1)] text-[hsl(var(--primary))]'
              : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] text-[hsl(var(--foreground))] hover:bg-[hsl(var(--muted))]'"
            @click="filterOpen = !filterOpen"
          >
            <SlidersHorizontal class="h-3.5 w-3.5" />
            <span>筛选</span>
            <span v-if="activeFilterCount > 0" class="rounded-full bg-[hsl(var(--primary))] px-1.5 py-0.2 text-[10px] font-bold text-[hsl(var(--primary-foreground))]">
              {{ activeFilterCount }}
            </span>
          </button>
        </div>
      </div>

      <!-- F-064c-2: Collapsible TMDB Discover Filter Panel -->
      <div v-if="!isTmdbSearchMode && filterOpen" class="glass-panel space-y-3.5 p-4 text-xs">
        <div v-if="isUpcomingDisabled" class="rounded-lg border border-amber-500/35 bg-amber-500/10 px-3 py-2 text-[11px] text-amber-700 dark:text-amber-300">
          「即将上映」榜单仅支持语言筛选，年份 / 类型片 / 最低评分筛选已自动置灰。
        </div>
        <div class="flex flex-wrap items-center gap-4">
          <div class="flex items-center gap-1.5" :class="isUpcomingDisabled ? 'opacity-45 pointer-events-none' : ''">
            <span class="font-medium text-[hsl(var(--muted-foreground))]">年份</span>
            <select
              :value="tmdbFilters.yearFrom ?? ''"
              class="h-8 rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs"
              @change="updateFilterField('yearFrom', ($event.target as HTMLSelectElement).value ? Number(($event.target as HTMLSelectElement).value) : null)"
            >
              <option value="">不限起始</option>
              <option v-for="y in YEAR_OPTIONS" :key="`yf-${y}`" :value="y">{{ y }}</option>
            </select>
            <span>—</span>
            <select
              :value="tmdbFilters.yearTo ?? ''"
              class="h-8 rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs"
              @change="updateFilterField('yearTo', ($event.target as HTMLSelectElement).value ? Number(($event.target as HTMLSelectElement).value) : null)"
            >
              <option value="">不限结束</option>
              <option v-for="y in YEAR_OPTIONS" :key="`yt-${y}`" :value="y">{{ y }}</option>
            </select>
          </div>

          <div class="flex flex-wrap items-center gap-1.5">
            <span class="font-medium text-[hsl(var(--muted-foreground))]">语言</span>
            <button
              v-for="lang in LANGUAGE_OPTIONS"
              :key="lang.key"
              type="button"
              class="rounded-full border px-2.5 py-1 text-[11px] transition cursor-pointer"
              :class="(tmdbFilters.language || '') === lang.key
                ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))] font-semibold'
                : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
              @click="updateFilterField('language', lang.key || null)"
            >
              {{ lang.label }}
            </button>
          </div>

          <div class="flex items-center gap-2" :class="isUpcomingDisabled ? 'opacity-45 pointer-events-none' : ''">
            <span class="font-medium text-[hsl(var(--muted-foreground))]">最低评分</span>
            <input
              type="range"
              min="0"
              max="9"
              step="0.5"
              :value="tmdbFilters.minVote ?? 0"
              class="w-24 accent-[hsl(var(--primary))]"
              @input="updateFilterField('minVote', Number(($event.target as HTMLInputElement).value) || null)"
            />
            <span class="w-8 font-semibold tabular-nums text-[hsl(var(--foreground))]">
              {{ tmdbFilters.minVote ? `${tmdbFilters.minVote.toFixed(1)}+` : '不限' }}
            </span>
          </div>
        </div>

        <div class="space-y-2" :class="isUpcomingDisabled ? 'opacity-45 pointer-events-none' : ''">
          <div class="flex items-center gap-2">
            <span class="font-medium text-[hsl(var(--muted-foreground))]">类型片</span>
            <div class="inline-flex rounded-full bg-[hsl(var(--muted))] p-0.5 text-[10px]">
              <button
                type="button"
                class="rounded-full px-2 py-0.5 cursor-pointer"
                :class="tmdbFilters.genreMode === 'any' ? 'bg-[hsl(var(--card))] font-semibold text-[hsl(var(--foreground))] shadow-sm' : 'text-[hsl(var(--muted-foreground))]'"
                @click="updateFilterField('genreMode', 'any')"
              >
                任一 (OR)
              </button>
              <button
                type="button"
                class="rounded-full px-2 py-0.5 cursor-pointer"
                :class="tmdbFilters.genreMode === 'all' ? 'bg-[hsl(var(--card))] font-semibold text-[hsl(var(--foreground))] shadow-sm' : 'text-[hsl(var(--muted-foreground))]'"
                @click="updateFilterField('genreMode', 'all')"
              >
                全部 (AND)
              </button>
            </div>
          </div>
          <div class="flex flex-wrap gap-1.5">
            <button
              v-for="g in activeGenreList"
              :key="g.id"
              type="button"
              class="rounded-full border px-2.5 py-1 text-[11px] transition cursor-pointer"
              :class="tmdbFilters.genres.includes(g.id)
                ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.14)] font-semibold text-[hsl(var(--primary))]'
                : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
              @click="toggleGenre(g.id)"
            >
              {{ g.name }}
            </button>
          </div>
        </div>
      </div>

      <!-- Loading -->
      <div v-if="tmdbLoading && !tmdbItems.length" class="grid grid-cols-2 gap-4 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5 xl:grid-cols-6">
        <div v-for="i in 12" :key="i" class="space-y-2.5">
          <div class="aspect-[2/3] animate-pulse rounded-2xl bg-[hsl(var(--muted))]" />
          <div class="h-4 w-3/4 animate-pulse rounded bg-[hsl(var(--muted))]" />
        </div>
      </div>

      <!-- Not configured -->
      <div v-else-if="!tmdbConfigured" class="glass-card flex flex-col items-center justify-center py-14 text-center">
        <Film class="mb-3 h-10 w-10 text-[hsl(var(--muted-foreground)/0.5)]" />
        <p class="text-sm font-medium text-[hsl(var(--foreground))]">尚未配置 TMDB API Key</p>
        <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">请前往「系统设置 → TMDB 设置」填写 API Key，即可浏览热门电影 / 剧集 / 高分榜与实时搜索。</p>
      </div>

      <!-- Empty -->
      <div v-else-if="!tmdbItems.length" class="glass-card flex flex-col items-center justify-center py-14">
        <Film class="mb-3 h-10 w-10 text-[hsl(var(--muted-foreground)/0.5)]" />
        <p class="text-sm font-medium text-[hsl(var(--muted-foreground))]">
          {{ isTmdbSearchMode ? `未找到「${searchQuery}」的 TMDB 结果` : '暂无 TMDB 榜单数据，请检查网络或代理设置' }}
        </p>
      </div>

      <!-- TMDB poster wall -->
      <div v-else class="grid grid-cols-2 gap-4 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5 xl:grid-cols-6">
        <div
          v-for="item in tmdbItems"
          :key="item.id ?? bestTmdbTitle(item)"
          class="mp-poster-card group"
        >
          <!-- Poster -->
          <div class="relative aspect-[2/3] overflow-hidden bg-[hsl(var(--muted))]">
            <img
              v-if="tmdbPoster(item.poster_path)"
              :src="tmdbPoster(item.poster_path)"
              :alt="bestTmdbTitle(item)"
              class="h-full w-full object-cover transition-transform duration-500 ease-out group-hover:scale-108"
              loading="lazy"
            />
            <div v-else class="flex h-full items-center justify-center">
              <Film class="h-8 w-8 text-[hsl(var(--muted-foreground)/0.4)]" />
            </div>

            <!-- Media type + rating badges -->
            <div class="absolute top-2 left-2 flex items-center gap-1">
              <span
                v-if="item.media_type"
                class="rounded-full bg-[hsl(var(--primary)/0.9)] px-2 py-0.5 text-[10px] font-bold text-white shadow backdrop-blur-md"
              >
                {{ item.media_type === 'movie' ? '电影' : '剧集' }}
              </span>
              <span
                v-if="item.vote_average"
                class="inline-flex items-center gap-0.5 rounded-full bg-black/65 px-2 py-0.5 text-[10px] font-bold text-amber-400 backdrop-blur-md"
              >
                <Star class="h-2.5 w-2.5 fill-amber-400 text-amber-400" />
                {{ Number(item.vote_average).toFixed(1) }}
              </span>
            </div>

            <!-- Tracked check -->
            <div
              v-if="tmdbTracked(item)"
              class="absolute top-2 right-2 inline-flex h-6 w-6 items-center justify-center rounded-full bg-emerald-500/90 text-white shadow-md"
              title="已追剧"
            >
              <Check class="h-3.5 w-3.5" />
            </div>

            <!-- Poster-bleed frosted glass bar + solid high-contrast CTA -->
            <div class="absolute inset-x-0 bottom-0 flex items-end bg-gradient-to-t from-black/58 via-black/16 to-transparent p-2 opacity-0 transition-opacity duration-200 group-hover:opacity-100 [@media(hover:none)]:opacity-100">
              <div class="glass-poster-bar w-full rounded-[14px] p-1.5">
                <button
                  type="button"
                  class="glass-cta-solid inline-flex h-8 w-full items-center justify-center gap-1.5 rounded-full px-3 text-xs font-semibold transition active:scale-[0.98] disabled:opacity-60 cursor-pointer"
                  :disabled="item.media_type !== 'movie' && item.media_type !== 'tv'"
                  @click.stop="handleAddFromTmdb(item)"
                >
                  <component :is="tmdbTracked(item) ? Pencil : Plus" class="h-3.5 w-3.5" />
                  {{ tmdbTracked(item) ? '编辑任务' : '一键追剧' }}
                </button>
              </div>
            </div>
          </div>
          <!-- Info -->
          <div class="flex flex-col gap-0.5 p-2.5">
            <p class="truncate text-sm font-semibold text-[hsl(var(--foreground))]" :title="bestTmdbTitle(item)">
              {{ bestTmdbTitle(item) }}
            </p>
            <div class="flex items-center justify-between text-xs text-[hsl(var(--muted-foreground))]">
              <span v-if="tmdbYear(item)">{{ tmdbYear(item) }}</span>
              <span v-if="tmdbTracked(item)" class="text-[11px] font-medium text-emerald-500">已追剧</span>
            </div>
            <p v-if="item.overview" class="mt-1 line-clamp-2 text-[11px] leading-snug text-[hsl(var(--muted-foreground))]">
              {{ item.overview }}
            </p>
          </div>
        </div>
      </div>

      <!-- Fetching overlay -->
      <div v-if="tmdbFetching && tmdbItems.length" class="flex items-center gap-2 text-xs text-[hsl(var(--muted-foreground))]">
        <Loader2 class="h-3.5 w-3.5 animate-spin text-[hsl(var(--primary))]" />
        正在加载更多...
      </div>

      <!-- Pagination -->
      <div v-if="tmdbItems.length && tmdbTotalPages > 1" class="glass-panel flex items-center justify-between px-4 py-3">
        <Button size="sm" variant="outline" :disabled="currentTmdbPage <= 1" @click="tmdbPrevPage">
          上一页
        </Button>
        <span class="text-xs font-medium tabular-nums text-[hsl(var(--muted-foreground))]">
          第 {{ currentTmdbPage }} / {{ tmdbTotalPages }} 页
        </span>
        <Button size="sm" variant="outline" :disabled="currentTmdbPage >= tmdbTotalPages" @click="tmdbNextPage">
          下一页
        </Button>
      </div>
    </div>
  </div>
</template>
