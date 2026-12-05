<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import {
  CheckCircle2,
  Database,
  Film,
  Loader2,
  Search,
  Sparkles,
  X,
} from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { runManualScrape } from '@/api/organizeHub'
import { searchTMDB } from '@/api/media'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'
import type { TMDBBrief } from '@/types/media'
import type { ManualScrapeResult, OrganizeStorageKind } from '@/types/organizeHub'

export interface ManualScrapeContext {
  storage_kind: OrganizeStorageKind
  storage_label?: string
  account_id?: number | null
  account_name?: string
  paths: string[]
  is_dirs?: boolean[]
  suggested_title?: string
}

const props = defineProps<{
  open: boolean
  context: ManualScrapeContext | null
}>()

const emit = defineEmits<{
  (e: 'update:open', val: boolean): void
  (e: 'scraped', res: ManualScrapeResult): void
}>()

const { toast } = useToast()

const form = reactive({
  media_type: 'auto' as 'auto' | 'movie' | 'tv',
  tmdb_id: '' as string | number,
  title: '',
  year: '' as string | number,
  overwrite: true,
  download_images: true,
})

const showTmdbSearch = ref(false)
const tmdbQuery = ref('')
const tmdbSearching = ref(false)
const tmdbResults = ref<TMDBBrief[]>([])
const running = ref(false)
const result = ref<ManualScrapeResult | null>(null)

const displayPath = computed(() => {
  const list = props.context?.paths || []
  if (!list.length) return ''
  return list.length === 1 ? list[0] : `${list[0]} 等 ${list.length} 项`
})

watch(
  () => [props.open, props.context],
  ([isOpen]) => {
    if (!isOpen || !props.context) return
    form.media_type = 'auto'
    form.tmdb_id = ''
    form.title = ''
    form.year = ''
    form.overwrite = true
    form.download_images = true
    showTmdbSearch.value = false
    tmdbQuery.value = props.context.suggested_title || inferTitleFromPath(props.context.paths[0] || '')
    tmdbResults.value = []
    result.value = null
  },
  { immediate: true },
)

function inferTitleFromPath(pathStr: string): string {
  const segs = pathStr.replace(/\\/g, '/').split('/').filter(Boolean)
  if (!segs.length) return ''
  let leaf = segs[segs.length - 1]
  if (/^season\s*\d+$/i.test(leaf) && segs.length >= 2) {
    leaf = segs[segs.length - 2]
  }
  return leaf.replace(/\.[a-z0-9]{2,5}$/i, '').replace(/\s*\(\d{4}\)\s*$/, '').trim()
}

async function handleTmdbSearch() {
  const q = tmdbQuery.value.trim()
  if (!q) return
  tmdbSearching.value = true
  try {
    const res = await searchTMDB({
      q,
      type: form.media_type === 'auto' ? 'multi' : form.media_type,
    })
    tmdbResults.value = (res.items || []).slice(0, 8)
    if (!tmdbResults.value.length) {
      toast.info(`未找到与「${q}」匹配的 TMDB 条目`)
    }
  } catch (err) {
    toast.error(extractErrorMessage(err, 'TMDB 搜索失败'))
  } finally {
    tmdbSearching.value = false
  }
}

function pickTmdb(item: TMDBBrief) {
  if (item.id) form.tmdb_id = item.id
  form.title = String(item.title || item.name || '')
  const dt = String(item.release_date || item.first_air_date || '')
  if (dt.length >= 4) form.year = Number(dt.slice(0, 4))
  if (item.media_type === 'movie' || item.media_type === 'tv') {
    form.media_type = item.media_type
  }
  showTmdbSearch.value = false
  toast.success(`已绑定 TMDB #${item.id} · ${form.title}`)
}

async function handleSubmit() {
  if (!props.context?.paths?.length) return
  running.value = true
  result.value = null
  try {
    const res = await runManualScrape({
      storage_kind: props.context.storage_kind,
      account_id: props.context.account_id ?? null,
      account_name: props.context.account_name || '',
      paths: props.context.paths,
      is_dirs: props.context.is_dirs,
      media_type: form.media_type,
      tmdb_id: form.tmdb_id !== '' ? Number(form.tmdb_id) : null,
      title: form.title.trim(),
      year: form.year !== '' ? Number(form.year) : null,
      overwrite: form.overwrite,
      download_images: form.download_images,
    })
    result.value = res
    if (res.ok && res.matched > 0) {
      toast.success(res.message)
      emit('scraped', res)
    } else if (res.matched === 0) {
      toast.info(res.message)
    } else {
      toast.info(res.message)
      emit('scraped', res)
    }
  } catch (err) {
    toast.error(extractErrorMessage(err, '手动刮削失败'))
  } finally {
    running.value = false
  }
}

function close() {
  emit('update:open', false)
}
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open && context"
      class="fixed inset-0 z-[85] flex items-end justify-center bg-black/45 p-2 backdrop-blur-[4px] sm:items-center sm:p-5"
      @click.self="close"
    >
      <div class="modal-surface flex max-h-[91dvh] w-full max-w-2xl flex-col overflow-hidden rounded-[24px] sm:max-h-[88vh] sm:rounded-[28px]">
        <!-- Header -->
        <div class="flex items-start justify-between gap-3 border-b border-[hsl(var(--border))] px-5 py-3.5">
          <div class="min-w-0">
            <div class="flex items-center gap-2">
              <Sparkles class="h-4 w-4 text-[hsl(var(--primary))]" />
              <h3 class="text-base font-semibold text-[hsl(var(--foreground))]">手动刮削</h3>
              <span class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                {{ context.storage_kind === 'cloud' ? '云盘 → 本地 STRM 刮削' : '本地目录刮削' }}
              </span>
            </div>
            <p class="mt-1 truncate text-xs text-[hsl(var(--muted-foreground))]" :title="displayPath">
              {{ displayPath }}
            </p>
          </div>
          <button
            type="button"
            class="rounded-full p-1.5 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] cursor-pointer"
            @click="close"
          >
            <X class="h-4 w-4" />
          </button>
        </div>

        <!-- Body（对齐 MP v2 手动刮削三列精简结构） -->
        <div class="max-h-[75vh] overflow-y-auto px-5 py-4 space-y-4">
          <div class="grid gap-3 sm:grid-cols-3">
            <!-- 类型 -->
            <div>
              <label class="mb-1 flex items-center gap-1 text-xs font-medium text-[hsl(var(--foreground))]">
                <Film class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
                类型
              </label>
              <select
                v-model="form.media_type"
                class="h-10 w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 text-xs"
              >
                <option value="auto">自动</option>
                <option value="tv">剧集 / 综艺</option>
                <option value="movie">电影</option>
              </select>
              <p class="mt-1 text-[11px] text-[hsl(var(--muted-foreground))]">文件的媒体类型</p>
            </div>

            <!-- 数据源 -->
            <div>
              <label class="mb-1 flex items-center gap-1 text-xs font-medium text-[hsl(var(--foreground))]">
                <Database class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
                数据源
              </label>
              <div class="flex h-10 items-center rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--muted)/0.3)] px-3 text-xs font-medium text-[hsl(var(--foreground))]">
                TheMovieDb
              </div>
              <p class="mt-1 text-[11px] text-[hsl(var(--muted-foreground))]">使用站内 TMDB 缓存与详情接口</p>
            </div>

            <!-- TMDB ID + 搜索按钮 -->
            <div>
              <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">TMDB ID（留空自动识别）</label>
              <div class="flex gap-1.5">
                <Input
                  v-model="form.tmdb_id"
                  type="number"
                  placeholder="输入编号或点放大镜搜片"
                  class="h-10 text-xs"
                />
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  class="h-10 shrink-0 px-2.5"
                  title="按名称搜索 TMDB 编号"
                  @click="showTmdbSearch = !showTmdbSearch"
                >
                  <Search class="h-4 w-4" />
                </Button>
              </div>
              <p class="mt-1 text-[11px] text-[hsl(var(--muted-foreground))]">
                <template v-if="form.tmdb_id && form.title">
                  已锁定：{{ form.title }}<template v-if="form.year"> ({{ form.year }})</template>
                </template>
                <template v-else>按名称查询媒体编号，留空自动识别</template>
              </p>
            </div>
          </div>

          <!-- 内嵌 TMDB 搜片面板 -->
          <div
            v-if="showTmdbSearch"
            class="rounded-xl border border-[hsl(var(--primary)/0.35)] bg-[hsl(var(--muted)/0.3)] p-3 space-y-2.5"
          >
            <div class="flex gap-2">
              <Input
                v-model="tmdbQuery"
                placeholder="输入片名搜 TMDB，例如：订阅男友 / 现在就出发"
                class="h-8 text-xs"
                @keyup.enter="handleTmdbSearch"
              />
              <Button type="button" size="sm" class="h-8 shrink-0" :disabled="tmdbSearching" @click="handleTmdbSearch">
                <Loader2 v-if="tmdbSearching" class="mr-1 h-3.5 w-3.5 animate-spin" />
                搜索
              </Button>
            </div>
            <div
              v-if="tmdbResults.length"
              class="max-h-48 divide-y divide-[hsl(var(--border)/0.5)] overflow-y-auto rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))]"
            >
              <button
                v-for="m in tmdbResults"
                :key="`${m.media_type}-${m.id}`"
                type="button"
                class="flex w-full items-center justify-between gap-2 px-3 py-2 text-left text-xs hover:bg-[hsl(var(--accent))] cursor-pointer"
                @click="pickTmdb(m)"
              >
                <div class="min-w-0">
                  <div class="truncate font-medium text-[hsl(var(--foreground))]">
                    {{ m.title || m.name }}
                    <span class="ml-1 text-[11px] text-[hsl(var(--muted-foreground))]">
                      ({{ (m.release_date || m.first_air_date || '').slice(0, 4) || '未知' }} · {{ m.media_type === 'movie' ? '电影' : '剧集' }})
                    </span>
                  </div>
                  <div class="truncate text-[11px] text-[hsl(var(--muted-foreground))]">{{ m.overview || '暂无简介' }}</div>
                </div>
                <span class="shrink-0 rounded bg-[hsl(var(--primary)/0.12)] px-1.5 py-0.5 font-mono text-[10px] text-[hsl(var(--primary))]">
                  #{{ m.id }}
                </span>
              </button>
            </div>
          </div>

          <!-- 覆盖与图片选项 -->
          <div class="flex flex-wrap items-center gap-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] px-3.5 py-2.5 text-xs">
            <label class="flex items-center gap-2 cursor-pointer">
              <input v-model="form.overwrite" type="checkbox" class="h-3.5 w-3.5 accent-[hsl(var(--primary))]" />
              <span>覆盖已有 NFO 与元数据</span>
            </label>
            <label class="flex items-center gap-2 cursor-pointer">
              <input v-model="form.download_images" type="checkbox" class="h-3.5 w-3.5 accent-[hsl(var(--primary))]" />
              <span>同步下载海报与背景图</span>
            </label>
          </div>

          <!-- 刮削结果回显 -->
          <div
            v-if="result"
            class="rounded-xl border p-3 text-xs space-y-1"
            :class="
              result.ok && result.matched > 0
                ? 'border-emerald-500/35 bg-emerald-500/8 text-emerald-700 dark:text-emerald-300'
                : 'border-amber-500/35 bg-amber-500/8 text-amber-700 dark:text-amber-300'
            "
          >
            <div class="flex items-center gap-1.5 font-semibold">
              <CheckCircle2 v-if="result.ok && result.matched > 0" class="h-4 w-4" />
              <span>{{ result.message }}</span>
            </div>
            <div v-for="(err, idx) in result.errors.slice(0, 6)" :key="idx" class="text-[11px] opacity-90">
              • {{ err }}
            </div>
          </div>
        </div>

        <!-- Footer -->
        <div class="flex items-center justify-end gap-2 border-t border-[hsl(var(--border))] px-5 py-3">
          <Button type="button" variant="outline" size="sm" @click="close">关闭</Button>
          <Button type="button" size="sm" :disabled="running" @click="handleSubmit">
            <Loader2 v-if="running" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
            <Sparkles v-else class="mr-1.5 h-3.5 w-3.5" />
            确认刮削
          </Button>
        </div>
      </div>
    </div>
  </Teleport>
</template>
