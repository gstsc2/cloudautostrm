<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import {
  FileSearch,
  FolderOpen,
  Image as ImageIcon,
  Loader2,
  Lock,
  Pencil,
  Play,
  RefreshCw,
  Search,
  Trash2,
  Unlock,
} from 'lucide-vue-next'

import { searchTMDB } from '@/api/media'
import {
  cleanScrapeOrphans,
  fetchScrapeDirs,
  fetchScrapeItems,
  fetchScrapeOrphans,
  refreshScrapeIndex,
  rematchScrapeItem,
  runScrape,
  scrapeSingleItem,
  toggleScrapeItemLock,
} from '@/api/strmScrape'
import MonitorModal from '@/components/business/monitor/MonitorModal.vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { useToast } from '@/composables/useToast'
import { TASK_RUN, TASK_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatTime, mediaTypeText } from '@/lib/monitorOrganize'
import { useAuthStore } from '@/stores/auth'
import type { TMDBBrief } from '@/types/media'
import type { ScrapeMode, StrmScrapeDirItem, StrmScrapeItem, StrmScrapeOrphan, StrmScrapeSummary } from '@/types/strmScrape'

const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const canRun = computed(() => auth.permissions.includes(TASK_RUN))
const { toast } = useToast()

const items = ref<StrmScrapeItem[]>([])
const dirs = ref<StrmScrapeDirItem[]>([])
const orphans = ref<StrmScrapeOrphan[]>([])
const summary = ref<StrmScrapeSummary>({ total: 0, scraped: 0, pending: 0, failed: 0, doubt: 0, missing_nfo: 0, locked: 0 })
const loading = ref(false)
const indexing = ref(false)
const scraping = ref(false)
const orphanModalOpen = ref(false)
const cleaningOrphans = ref(false)

const filter = reactive({
  q: '',
  status: '',
  dir_prefix: '',
  only_missing_nfo: false,
  mode: 'missing_only' as ScrapeMode,
  download_images: true,
  download_episode_thumbs: false,
})

const rematchModal = reactive({
  open: false,
  saving: false,
  item: null as StrmScrapeItem | null,
  tmdbQuery: '',
  tmdbSearching: false,
  tmdbSearched: false,
  tmdbError: '',
  tmdbResults: [] as TMDBBrief[],
  form: {
    media_type: 'movie' as 'movie' | 'tv',
    tmdb_id: '' as string | number,
    title: '',
    year: '' as string | number,
    season: '' as string | number,
    episode: '' as string | number,
    lock: true,
    download_images: true,
  },
})

async function loadAll() {
  loading.value = true
  try {
    const [listRes, dirsRes] = await Promise.all([
      fetchScrapeItems({
        q: filter.q.trim() || undefined,
        status: filter.status || undefined,
        dir_prefix: filter.dir_prefix || undefined,
        only_missing_nfo: filter.only_missing_nfo || undefined,
        page: 1,
        page_size: 100,
      }),
      fetchScrapeDirs(),
    ])
    items.value = listRes.items
    summary.value = listRes.summary
    dirs.value = dirsRes
  } catch (error) {
    toast.error(extractErrorMessage(error, '加载 STRM 刮削列表失败'))
  } finally {
    loading.value = false
  }
}

async function handleRefreshIndex() {
  indexing.value = true
  try {
    const res = await refreshScrapeIndex()
    toast.success(res.message || '索引刷新完成')
    await loadAll()
  } catch (error) {
    toast.error(extractErrorMessage(error, '刷新索引失败'))
  } finally {
    indexing.value = false
  }
}

async function handleRunScrape() {
  scraping.value = true
  try {
    const res = await runScrape({
      mode: filter.mode,
      dir_prefix: filter.dir_prefix || null,
      download_images: filter.download_images,
      download_episode_thumbs: filter.download_episode_thumbs,
    })
    toast.success(res.message || '刮削完成')
    await loadAll()
  } catch (error) {
    toast.error(extractErrorMessage(error, '刮削失败'))
  } finally {
    scraping.value = false
  }
}

async function handleScrapeOne(row: StrmScrapeItem) {
  try {
    await scrapeSingleItem(row.id, filter.download_images)
    toast.success(`已重新刮削 ${row.file_name}`)
    await loadAll()
  } catch (error) {
    toast.error(extractErrorMessage(error, '刮削条目失败'))
  }
}

async function handleToggleLock(row: StrmScrapeItem) {
  try {
    await toggleScrapeItemLock(row.id, !row.locked)
    row.locked = !row.locked
    toast.success(row.locked ? '已锁定匹配' : '已解除锁定')
  } catch (error) {
    toast.error(extractErrorMessage(error, '切换锁定失败'))
  }
}

function guessSearchQuery(row: StrmScrapeItem): string {
  if (row.title?.trim()) return row.title.trim()
  const base = (row.file_name || '').replace(/\.[^.]+$/, '')
  return base.replace(/[._]+/g, ' ').replace(/\b(19|20)\d{2}\b.*$/, '').trim() || base
}

function openRematch(row: StrmScrapeItem) {
  rematchModal.item = row
  rematchModal.tmdbQuery = guessSearchQuery(row)
  rematchModal.tmdbSearching = false
  rematchModal.tmdbSearched = false
  rematchModal.tmdbError = ''
  rematchModal.tmdbResults = []
  rematchModal.form.media_type = row.media_type === 'tv' ? 'tv' : 'movie'
  rematchModal.form.tmdb_id = row.tmdb_id ?? ''
  rematchModal.form.title = row.title || ''
  rematchModal.form.year = row.year ?? ''
  rematchModal.form.season = row.season ?? ''
  rematchModal.form.episode = row.episode ?? ''
  rematchModal.form.lock = true
  rematchModal.form.download_images = filter.download_images
  rematchModal.open = true
}

function tmdbResultTitle(item: TMDBBrief): string {
  return String(item.title || item.name || item.original_title || item.original_name || '').trim()
}

function tmdbResultYear(item: TMDBBrief): string {
  const raw = String(item.release_date || item.first_air_date || '').trim()
  return raw.length >= 4 ? raw.slice(0, 4) : ''
}

function tmdbThumbUrl(path?: string | null): string {
  if (!path) return ''
  return `https://image.tmdb.org/t/p/w92${path}`
}

async function handleSearchRematchTmdb() {
  const q = rematchModal.tmdbQuery.trim()
  if (!q) {
    toast.error('请输入剧名或片名再搜索 TMDB')
    return
  }
  rematchModal.tmdbSearching = true
  rematchModal.tmdbError = ''
  try {
    const res = await searchTMDB({ q, type: 'multi', page: 1 })
    rematchModal.tmdbSearched = true
    if (!res.configured) {
      rematchModal.tmdbResults = []
      rematchModal.tmdbError = '尚未配置 TMDB API Key，请前往「系统设置 → TMDB 设置」填写'
      return
    }
    rematchModal.tmdbResults = (res.items || []).filter(
      (it) => (it.media_type === 'movie' || it.media_type === 'tv') && Number(it.id) > 0,
    ).slice(0, 12)
  } catch (error) {
    rematchModal.tmdbSearched = true
    rematchModal.tmdbResults = []
    rematchModal.tmdbError = extractErrorMessage(error, '搜索 TMDB 失败')
  } finally {
    rematchModal.tmdbSearching = false
  }
}

function applyRematchTmdbCandidate(item: TMDBBrief) {
  const mt = item.media_type === 'tv' ? 'tv' : 'movie'
  const title = tmdbResultTitle(item)
  const year = tmdbResultYear(item)
  rematchModal.form.media_type = mt
  rematchModal.form.tmdb_id = Number(item.id) || ''
  if (title) rematchModal.form.title = title
  if (year) rematchModal.form.year = Number(year)
  rematchModal.tmdbResults = []
  rematchModal.tmdbSearched = false
  toast.success(`已填入 ${title || `TMDB #${item.id}`}${year ? ` (${year})` : ''}`)
}

async function submitRematch() {
  if (!rematchModal.item) return
  const tid = Number(rematchModal.form.tmdb_id)
  if (!Number.isFinite(tid) || tid <= 0) {
    toast.error('请填写有效的 TMDB ID')
    return
  }
  rematchModal.saving = true
  try {
    await rematchScrapeItem(rematchModal.item.id, {
      media_type: rematchModal.form.media_type,
      tmdb_id: Math.trunc(tid),
      title: rematchModal.form.title.trim() || null,
      year: rematchModal.form.year !== '' ? Number(rematchModal.form.year) : null,
      season: rematchModal.form.season !== '' ? Number(rematchModal.form.season) : null,
      episode: rematchModal.form.episode !== '' ? Number(rematchModal.form.episode) : null,
      lock: rematchModal.form.lock,
      rescrape: true,
      download_images: rematchModal.form.download_images,
    })
    toast.success('已重新匹配并写入 NFO')
    rematchModal.open = false
    await loadAll()
  } catch (error) {
    toast.error(extractErrorMessage(error, '重新匹配失败'))
  } finally {
    rematchModal.saving = false
  }
}

async function openOrphans() {
  orphanModalOpen.value = true
  try {
    orphans.value = await fetchScrapeOrphans()
  } catch (error) {
    toast.error(extractErrorMessage(error, '扫描孤立元数据失败'))
  }
}

async function handleCleanOrphans() {
  cleaningOrphans.value = true
  try {
    const res = await cleanScrapeOrphans()
    toast.success(`已清理 ${res.deleted} 个孤立元数据文件`)
    orphans.value = await fetchScrapeOrphans()
  } catch (error) {
    toast.error(extractErrorMessage(error, '清理孤立元数据失败'))
  } finally {
    cleaningOrphans.value = false
  }
}

onMounted(loadAll)
</script>

<template>
  <div class="space-y-4">
    <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.2)] px-3.5 py-2 text-xs text-[hsl(var(--muted-foreground))]">
      <span class="font-medium text-[hsl(var(--foreground))]">定位说明：</span>
      「NFO 刮削」专责给本地 <code>.strm</code> 批量补全 <code>.nfo</code> 元数据与海报/背景图（<strong>绝不移动或修改网盘原文件</strong>）；新文件自动入库归类请用<strong>「整理 → 监控与整理目录」</strong>，存量目录改名、搬移或手动刮削请用<strong>「整理 → 文件管理」</strong>。
    </div>
    <!-- 汇总卡片 -->
    <div class="grid grid-cols-2 gap-2 sm:grid-cols-4 lg:grid-cols-7">
      <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3 py-2">
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">全部 STRM</div>
        <div class="mt-0.5 text-base font-semibold">{{ summary.total }}</div>
      </div>
      <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3 py-2">
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">已刮削</div>
        <div class="mt-0.5 text-base font-semibold text-emerald-600">{{ summary.scraped }}</div>
      </div>
      <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3 py-2">
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">待刮削</div>
        <div class="mt-0.5 text-base font-semibold">{{ summary.pending }}</div>
      </div>
      <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3 py-2">
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">存疑</div>
        <div class="mt-0.5 text-base font-semibold text-amber-600">{{ summary.doubt }}</div>
      </div>
      <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3 py-2">
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">失败</div>
        <div class="mt-0.5 text-base font-semibold text-rose-600">{{ summary.failed }}</div>
      </div>
      <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3 py-2">
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">缺 NFO</div>
        <div class="mt-0.5 text-base font-semibold">{{ summary.missing_nfo }}</div>
      </div>
      <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3 py-2">
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">已锁定</div>
        <div class="mt-0.5 text-base font-semibold">{{ summary.locked }}</div>
      </div>
    </div>

    <!-- 工具栏 -->
    <div class="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3">
      <div class="flex flex-wrap items-center gap-2">
        <div class="relative w-56">
          <Search class="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[hsl(var(--muted-foreground))]" />
          <Input v-model="filter.q" class="pl-9" placeholder="搜索标题 / 文件名" @keyup.enter="loadAll" />
        </div>
        <select v-model="filter.dir_prefix" class="h-10 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs" @change="loadAll">
          <option value="">全部目录</option>
          <option v-for="d in dirs" :key="d.dir" :value="d.dir">{{ d.label }} ({{ d.total }})</option>
        </select>
        <select v-model="filter.status" class="h-10 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs" @change="loadAll">
          <option value="">全部状态</option>
          <option value="pending">待刮削</option>
          <option value="scraped">已刮削</option>
          <option value="doubt">存疑</option>
          <option value="failed">失败</option>
        </select>
        <select v-model="filter.mode" class="h-10 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs">
          <option value="missing_only">仅补缺失 NFO</option>
          <option value="overwrite">全量覆盖 NFO</option>
        </select>
        <label class="flex items-center gap-1.5 text-xs">
          <input v-model="filter.download_images" type="checkbox" class="h-3.5 w-3.5" />
          下载海报/背景图
        </label>
        <label class="flex items-center gap-1.5 text-xs">
          <input v-model="filter.download_episode_thumbs" type="checkbox" class="h-3.5 w-3.5" />
          分集缩略图
        </label>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <Button variant="outline" size="sm" :disabled="!canRun || indexing" @click="handleRefreshIndex">
          <Loader2 v-if="indexing" class="mr-1 h-3.5 w-3.5 animate-spin" />
          <FolderOpen v-else class="mr-1 h-3.5 w-3.5" />
          刷新索引
        </Button>
        <Button size="sm" :disabled="!canRun || scraping" @click="handleRunScrape">
          <Loader2 v-if="scraping" class="mr-1 h-3.5 w-3.5 animate-spin" />
          <Play v-else class="mr-1 h-3.5 w-3.5" />
          开始刮削
        </Button>
        <Button variant="outline" size="sm" @click="openOrphans">
          <Trash2 class="mr-1 h-3.5 w-3.5" />
          清理孤立元数据
        </Button>
      </div>
    </div>

    <!-- 列表 -->
    <div class="overflow-hidden rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))]">
      <div v-if="!items.length" class="px-4 py-14 text-center text-sm text-[hsl(var(--muted-foreground))]">
        <FileSearch class="mx-auto mb-2 h-8 w-8 opacity-60" />
        暂无 STRM 条目；若本地 STRM 目录已有文件，请先点「刷新索引」扫盘入库。
      </div>
      <div v-else class="overflow-x-auto">
        <table class="mp-table-lg w-full text-xs">
          <thead class="bg-[hsl(var(--muted))]/60 text-left text-[hsl(var(--muted-foreground))]">
            <tr>
              <th class="px-3 py-2.5">路径 / 文件名</th>
              <th class="px-3 py-2.5">类型</th>
              <th class="px-3 py-2.5">识别结果</th>
              <th class="px-3 py-2.5">TMDB</th>
              <th class="px-3 py-2.5">产物</th>
              <th class="px-3 py-2.5">状态</th>
              <th class="px-3 py-2.5 text-right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in items" :key="row.id" class="border-t border-[hsl(var(--border))] hover:bg-[hsl(var(--muted))]/25">
              <td class="max-w-[260px] truncate px-3 py-2 font-mono" :title="row.rel_path">{{ row.rel_path }}</td>
              <td class="px-3 py-2">{{ mediaTypeText(row.media_type) }}</td>
              <td class="max-w-[200px] truncate px-3 py-2">
                {{ row.title || '—' }}
                <span v-if="row.year" class="text-[hsl(var(--muted-foreground))]">({{ row.year }})</span>
                <span v-if="row.season != null || row.episode != null" class="ml-1 font-mono text-[hsl(var(--muted-foreground))]">
                  S{{ String(row.season ?? 0).padStart(2, '0') }}E{{ String(row.episode ?? 0).padStart(2, '0') }}
                </span>
              </td>
              <td class="px-3 py-2">{{ row.tmdb_id ?? '—' }}</td>
              <td class="px-3 py-2">
                <div class="flex items-center gap-1">
                  <span class="pill" :class="row.has_nfo ? 'pill--success' : 'pill--muted'">NFO</span>
                  <span class="pill" :class="row.has_poster ? 'pill--success' : 'pill--muted'">
                    <ImageIcon class="h-2.5 w-2.5" />
                    海报
                  </span>
                </div>
              </td>
              <td class="px-3 py-2">
                <span
                  class="pill"
                  :class="row.status === 'scraped' ? 'pill--success' : row.status === 'failed' ? 'pill--danger' : row.status === 'doubt' ? 'pill--warning' : 'pill--muted'"
                  :title="row.error || ''"
                >
                  {{ row.status }}
                </span>
                <div v-if="row.scraped_at" class="mt-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
                  {{ formatTime(row.scraped_at) }}
                </div>
              </td>
              <td class="px-3 py-2 text-right">
                <div class="inline-flex items-center gap-1">
                  <Button v-if="canWrite" variant="ghost" size="sm" @click="handleToggleLock(row)">
                    <Lock v-if="row.locked" class="h-3.5 w-3.5 text-[hsl(var(--primary))]" />
                    <Unlock v-else class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
                  </Button>
                  <Button v-if="canWrite" variant="ghost" size="sm" @click="openRematch(row)">
                    <Pencil class="mr-1 h-3 w-3" />
                    重匹配
                  </Button>
                  <Button v-if="canRun" variant="ghost" size="sm" @click="handleScrapeOne(row)">
                    <RefreshCw class="mr-1 h-3 w-3" />
                    刮削
                  </Button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 手动重匹配弹窗 -->
    <MonitorModal :open="rematchModal.open" title="手动重匹配并刮削" :subtitle="rematchModal.item?.rel_path || ''" @close="rematchModal.open = false">
      <div class="space-y-3">
        <!-- 快捷搜索 TMDB（点选自动填入类型 / TMDB ID / 标题 / 年份） -->
        <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.28)] p-2.5 space-y-2">
          <div class="flex items-center justify-between gap-2">
            <span class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">快捷搜索 TMDB（点选自动回填 ID / 标题 / 年份）</span>
          </div>
          <div class="flex items-center gap-2">
            <Input
              v-model="rematchModal.tmdbQuery"
              placeholder="输入片名或剧名搜索 TMDB..."
              class="h-9 flex-1 text-xs"
              @keyup.enter="handleSearchRematchTmdb"
            />
            <Button
              size="sm"
              variant="outline"
              class="h-9 shrink-0 px-3"
              :disabled="rematchModal.tmdbSearching"
              @click="handleSearchRematchTmdb"
            >
              <Loader2 v-if="rematchModal.tmdbSearching" class="mr-1 h-3.5 w-3.5 animate-spin" />
              <Search v-else class="mr-1 h-3.5 w-3.5" />
              搜索
            </Button>
          </div>

          <div v-if="rematchModal.tmdbError" class="text-[11px] text-rose-500">
            {{ rematchModal.tmdbError }}
          </div>
          <div
            v-else-if="rematchModal.tmdbResults.length"
            class="max-h-48 overflow-y-auto divide-y divide-[hsl(var(--border)/0.6)] rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))]"
          >
            <button
              v-for="cand in rematchModal.tmdbResults"
              :key="`${cand.media_type}-${cand.id}`"
              type="button"
              class="flex w-full items-center gap-2.5 px-2.5 py-2 text-left transition-colors hover:bg-[hsl(var(--accent))] cursor-pointer"
              @click="applyRematchTmdbCandidate(cand)"
            >
              <img
                v-if="tmdbThumbUrl(cand.poster_path)"
                :src="tmdbThumbUrl(cand.poster_path)"
                :alt="tmdbResultTitle(cand)"
                class="h-11 w-8 shrink-0 rounded object-cover bg-[hsl(var(--muted))]"
                loading="lazy"
              />
              <div v-else class="flex h-11 w-8 shrink-0 items-center justify-center rounded bg-[hsl(var(--muted))] text-[10px] text-[hsl(var(--muted-foreground))]">
                无图
              </div>
              <div class="min-w-0 flex-1">
                <div class="flex items-center gap-1.5">
                  <span
                    class="shrink-0 rounded px-1.5 py-0.2 text-[10px] font-semibold"
                    :class="cand.media_type === 'tv' ? 'bg-sky-500/15 text-sky-600 dark:text-sky-400' : 'bg-amber-500/15 text-amber-600 dark:text-amber-400'"
                  >
                    {{ cand.media_type === 'tv' ? '剧集' : '电影' }}
                  </span>
                  <span class="truncate text-xs font-medium text-[hsl(var(--foreground))]">{{ tmdbResultTitle(cand) }}</span>
                  <span v-if="tmdbResultYear(cand)" class="shrink-0 text-[11px] text-[hsl(var(--muted-foreground))]">
                    ({{ tmdbResultYear(cand) }})
                  </span>
                </div>
                <div class="mt-0.5 flex items-center gap-2 text-[11px] text-[hsl(var(--muted-foreground))]">
                  <span class="font-mono">TMDB #{{ cand.id }}</span>
                  <span v-if="cand.vote_average">★ {{ Number(cand.vote_average).toFixed(1) }}</span>
                  <span v-if="cand.original_title || cand.original_name" class="truncate opacity-80">
                    {{ cand.original_title || cand.original_name }}
                  </span>
                </div>
              </div>
            </button>
          </div>
          <div
            v-else-if="rematchModal.tmdbSearched && !rematchModal.tmdbSearching"
            class="text-[11px] text-[hsl(var(--muted-foreground))]"
          >
            未找到匹配结果，可尝试精简关键词或直接手动填写 TMDB ID。
          </div>
        </div>

        <div class="grid gap-3 sm:grid-cols-2">
          <label class="block">
            <span class="field-label">媒体类型</span>
            <select v-model="rematchModal.form.media_type" class="field-input">
              <option value="movie">电影</option>
              <option value="tv">剧集</option>
            </select>
          </label>
          <label class="block">
            <span class="field-label">TMDB ID（必填）</span>
            <Input v-model="rematchModal.form.tmdb_id" type="number" placeholder="如 10191" />
          </label>
        </div>
        <div class="grid gap-3 sm:grid-cols-3">
          <label class="block sm:col-span-2">
            <span class="field-label">标题（留空取 TMDB）</span>
            <Input v-model="rematchModal.form.title" />
          </label>
          <label class="block">
            <span class="field-label">年份</span>
            <Input v-model="rematchModal.form.year" type="number" />
          </label>
        </div>
        <div v-if="rematchModal.form.media_type === 'tv'" class="grid gap-3 sm:grid-cols-2">
          <label class="block">
            <span class="field-label">季</span>
            <Input v-model="rematchModal.form.season" type="number" min="0" />
          </label>
          <label class="block">
            <span class="field-label">集</span>
            <Input v-model="rematchModal.form.episode" type="number" min="0" />
          </label>
        </div>
        <div class="flex items-center gap-6">
          <div class="flex items-center gap-2 text-xs">
            <ToggleSwitch v-model="rematchModal.form.lock" />
            <span>锁定（全量刮削时不覆盖此匹配）</span>
          </div>
          <div class="flex items-center gap-2 text-xs">
            <ToggleSwitch v-model="rematchModal.form.download_images" />
            <span>同时下载海报/背景图</span>
          </div>
        </div>
      </div>
      <template #footer>
        <Button variant="outline" size="sm" @click="rematchModal.open = false">取消</Button>
        <Button size="sm" :disabled="rematchModal.saving" @click="submitRematch">
          {{ rematchModal.saving ? '处理中…' : '保存并写入 NFO' }}
        </Button>
      </template>
    </MonitorModal>

    <!-- 孤立元数据清理弹窗 -->
    <MonitorModal :open="orphanModalOpen" title="孤立元数据清理" subtitle="没有对应 .strm 的残留 .nfo / poster.jpg / fanart.jpg / -thumb.jpg" @close="orphanModalOpen = false">
      <div v-if="!orphans.length" class="py-8 text-center text-xs text-[hsl(var(--muted-foreground))]">
        未发现孤立元数据文件
      </div>
      <div v-else class="max-h-80 overflow-auto rounded-lg border border-[hsl(var(--border))]">
        <table class="mp-table w-full text-xs">
          <thead class="bg-[hsl(var(--muted))]/60 text-left">
            <tr>
              <th class="px-3 py-2">相对路径</th>
              <th class="px-3 py-2">原因</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="o in orphans" :key="o.rel_path" class="border-t border-[hsl(var(--border))]">
              <td class="px-3 py-1.5 font-mono">{{ o.rel_path }}</td>
              <td class="px-3 py-1.5 text-[hsl(var(--muted-foreground))]">{{ o.reason }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <template #footer>
        <Button variant="outline" size="sm" @click="orphanModalOpen = false">关闭</Button>
        <Button size="sm" variant="destructive" :disabled="!orphans.length || cleaningOrphans || !canWrite" @click="handleCleanOrphans">
          {{ cleaningOrphans ? '清理中…' : `一键清理 (${orphans.length})` }}
        </Button>
      </template>
    </MonitorModal>
  </div>
</template>
