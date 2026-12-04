<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import {
  AlertTriangle,
  CheckCircle2,
  Cloud,
  Eye,
  HardDrive,
  Loader2,
  Play,
  Search,
  Sparkles,
  Wand2,
  X,
} from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { applyManualOrganize, previewManualOrganize } from '@/api/organizeHub'
import { searchTMDB } from '@/api/media'
import { visionIdentifyPlanItem } from '@/api/monitorOrganize'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'
import type { TMDBBrief } from '@/types/media'
import type {
  ManualOrganizeApplyResult,
  ManualOrganizeItemInput,
  ManualOrganizePreviewResult,
  OrganizeStorageKind,
} from '@/types/organizeHub'

export interface ManualOrganizeContext {
  storage_kind: OrganizeStorageKind
  storage_label?: string
  account_id?: number | null
  account_name?: string
  target_root?: string
  media_type?: string
  title?: string
  year?: number | null
  season?: number | null
  episode?: number | null
  tmdb_id?: number | null
  category?: string
  plan_item_id?: number | null
  items: ManualOrganizeItemInput[]
}

const props = defineProps<{
  open: boolean
  context: ManualOrganizeContext | null
}>()

const emit = defineEmits<{
  (e: 'update:open', val: boolean): void
  (e: 'applied', res: ManualOrganizeApplyResult): void
}>()

const { toast } = useToast()

const form = reactive({
  action: 'auto' as 'auto' | 'move' | 'rename' | 'hardlink' | 'symlink' | 'copy',
  target_root: '',
  media_type: 'tv' as 'tv' | 'movie',
  title: '',
  year: '' as string | number,
  season: '' as string | number,
  episode: '' as string | number,
  episode_offset: '',
  part: '',
  version_tag: '',
  tmdb_id: '' as string | number,
  category: '',
  sync_strm: true,
  scrape_nfo: true,
  save_as_identify_word: false,
})

const previewing = ref(false)
const applying = ref(false)
const previewResult = ref<ManualOrganizePreviewResult | null>(null)
const applyResult = ref<ManualOrganizeApplyResult | null>(null)

// 内嵌 TMDB 搜片小浮层
const showTmdbSearch = ref(false)
const tmdbQuery = ref('')
const tmdbSearching = ref(false)
const tmdbResults = ref<TMDBBrief[]>([])

// 单条 plan_item AI 看图识片
const visionLoading = ref(false)

const isCloud = computed(() => (props.context?.storage_kind || 'cloud') === 'cloud')
const itemCount = computed(() => props.context?.items?.length || 0)

const actionOptions = computed(() =>
  isCloud.value
    ? [
        { value: 'auto', label: '自动（推荐）' },
        { value: 'move', label: '移动并重命名' },
        { value: 'rename', label: '仅原地重命名' },
      ]
    : [
        { value: 'auto', label: '自动（移动）' },
        { value: 'move', label: '移动' },
        { value: 'hardlink', label: '硬链接' },
        { value: 'symlink', label: '软链接' },
        { value: 'copy', label: '复制' },
      ],
)

watch(
  () => [props.open, props.context],
  ([isOpen]) => {
    if (!isOpen || !props.context) return
    form.action = 'auto'
    form.target_root = props.context.target_root || ''
    form.media_type = props.context.media_type === 'movie' ? 'movie' : 'tv'
    form.title = props.context.title || ''
    form.year = props.context.year ?? ''
    form.season = props.context.season ?? ''
    form.episode = props.context.items.length === 1 ? (props.context.episode ?? '') : ''
    form.episode_offset = ''
    form.part = ''
    form.version_tag = ''
    form.tmdb_id = props.context.tmdb_id ?? ''
    form.category = props.context.category || ''
    form.sync_strm = true
    form.scrape_nfo = true
    form.save_as_identify_word = false
    previewResult.value = null
    applyResult.value = null
    showTmdbSearch.value = false
    tmdbQuery.value = props.context.title || ''
    tmdbResults.value = []
  },
  { immediate: true },
)

function buildPayload() {
  if (!props.context) return null
  return {
    storage_kind: props.context.storage_kind,
    account_id: props.context.account_id ?? null,
    account_name: props.context.account_name || '',
    action: form.action,
    target_root: form.target_root.trim(),
    media_type: form.media_type,
    title: form.title.trim(),
    year: form.year !== '' ? Number(form.year) : null,
    season: form.media_type === 'tv' && form.season !== '' ? Number(form.season) : null,
    episode: form.media_type === 'tv' && form.episode !== '' ? Number(form.episode) : null,
    episode_offset: form.episode_offset.trim(),
    part: form.part.trim(),
    version_tag: form.version_tag.trim(),
    tmdb_id: form.tmdb_id !== '' ? Number(form.tmdb_id) : null,
    category: form.category.trim(),
    sync_strm: form.sync_strm,
    scrape_nfo: form.scrape_nfo,
    save_as_identify_word: form.save_as_identify_word,
    items: props.context.items,
  }
}

async function handleTmdbSearch() {
  const q = tmdbQuery.value.trim()
  if (!q) return
  tmdbSearching.value = true
  try {
    const res = await searchTMDB({ q, type: form.media_type })
    tmdbResults.value = (res.items || []).slice(0, 8)
  } catch (err) {
    toast.error(extractErrorMessage(err, 'TMDB 搜索失败'))
  } finally {
    tmdbSearching.value = false
  }
}

function pickTmdb(item: TMDBBrief) {
  if (item.id) form.tmdb_id = item.id
  form.title = String(item.title || item.name || form.title || '')
  const dt = String(item.release_date || item.first_air_date || '')
  if (dt.length >= 4) form.year = Number(dt.slice(0, 4))
  if (item.media_type === 'movie' || item.media_type === 'tv') {
    form.media_type = item.media_type
  }
  showTmdbSearch.value = false
  toast.success(`已锁定 TMDB #${item.id} · ${form.title}`)
}

async function handleVisionIdentify() {
  const itemId = props.context?.plan_item_id
  if (!itemId) return
  visionLoading.value = true
  try {
    const res = await visionIdentifyPlanItem(itemId)
    if (res.title) form.title = res.title
    if (res.year) form.year = res.year
    if (res.season !== null && res.season !== undefined) form.season = res.season
    if (res.episode !== null && res.episode !== undefined) form.episode = res.episode
    if (res.media_type === 'movie' || res.media_type === 'tv') form.media_type = res.media_type
    toast.success(`AI 看图识别完成：${res.title || '已回填'}`, {
      description: res.reason || '已自动回填上方表单，可先点击预览核对',
    })
  } catch (err) {
    toast.error(extractErrorMessage(err, 'AI 看图识片失败'))
  } finally {
    visionLoading.value = false
  }
}

async function handlePreview() {
  const payload = buildPayload()
  if (!payload) return
  previewing.value = true
  applyResult.value = null
  try {
    previewResult.value = await previewManualOrganize(payload)
  } catch (err) {
    toast.error(extractErrorMessage(err, '生成整理预览失败'))
  } finally {
    previewing.value = false
  }
}

async function handleApply() {
  const payload = buildPayload()
  if (!payload) return
  applying.value = true
  try {
    const res = await applyManualOrganize(payload)
    applyResult.value = res
    toast.success(`手动整理完成：成功 ${res.succeeded} / 跳过 ${res.skipped} / 失败 ${res.failed}`)
    emit('applied', res)
  } catch (err) {
    toast.error(extractErrorMessage(err, '执行整理失败'))
  } finally {
    applying.value = false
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
      class="fixed inset-0 z-[80] flex justify-end bg-black/50 backdrop-blur-[2px]"
      @click.self="close"
    >
      <div class="flex h-full w-full max-w-2xl flex-col border-l border-[hsl(var(--border))] bg-[hsl(var(--background))] shadow-2xl">
        <!-- Header -->
        <div class="flex items-center justify-between gap-3 border-b border-[hsl(var(--border))] px-5 py-3.5">
          <div class="min-w-0">
            <div class="flex items-center gap-2">
              <Wand2 class="h-4 w-4 text-[hsl(var(--primary))]" />
              <h3 class="text-base font-semibold text-[hsl(var(--foreground))]">手动整理</h3>
              <span
                class="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium"
                :class="
                  isCloud
                    ? 'bg-sky-500/15 text-sky-700 dark:text-sky-300'
                    : 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                "
              >
                <Cloud v-if="isCloud" class="h-3 w-3" />
                <HardDrive v-else class="h-3 w-3" />
                {{ isCloud ? `${context.storage_label || context.account_name || '云盘'} · 云端整理` : '本地 · 硬盘媒体整理' }}
              </span>
              <span class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                共 {{ itemCount }} 项
              </span>
            </div>
            <p class="mt-0.5 truncate text-xs text-[hsl(var(--muted-foreground))]">
              {{ context.items[0]?.origin_path || context.items[0]?.path || context.items[0]?.name }}
              <template v-if="itemCount > 1"> 等 {{ itemCount }} 个文件</template>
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

        <!-- Body -->
        <div class="flex-1 overflow-y-auto px-5 py-4 space-y-4">
          <!-- 整理方式 & 目标目录 -->
          <div class="grid gap-3 sm:grid-cols-2">
            <div>
              <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">整理方式</label>
              <select
                v-model="form.action"
                class="h-9 w-full rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs"
              >
                <option v-for="opt in actionOptions" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">目标根目录（留空则原地整理）</label>
              <Input v-model="form.target_root" placeholder="如：/媒体库/电视剧/综艺" class="h-9 text-xs" />
            </div>
          </div>

          <!-- 类型 / TMDB ID + 内嵌搜片 + AI 看图识片 -->
          <div class="grid gap-3 sm:grid-cols-3">
            <div>
              <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">媒体类型</label>
              <div class="grid grid-cols-2 gap-1 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.4)] p-1">
                <button
                  type="button"
                  class="rounded-md py-1 text-xs font-medium transition cursor-pointer"
                  :class="form.media_type === 'tv' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))]'"
                  @click="form.media_type = 'tv'"
                >
                  剧集 / 综艺
                </button>
                <button
                  type="button"
                  class="rounded-md py-1 text-xs font-medium transition cursor-pointer"
                  :class="form.media_type === 'movie' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))]'"
                  @click="form.media_type = 'movie'"
                >
                  电影
                </button>
              </div>
            </div>
            <div class="sm:col-span-2">
              <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">TMDB ID（可选强锁定）</label>
              <div class="flex gap-1.5">
                <Input v-model="form.tmdb_id" type="number" placeholder="输入 TMDB ID 或点击搜片" class="h-9 text-xs" />
                <Button type="button" variant="outline" size="sm" class="h-9 shrink-0" @click="showTmdbSearch = !showTmdbSearch">
                  <Search class="mr-1 h-3.5 w-3.5" />
                  搜片
                </Button>
                <Button
                  v-if="context.plan_item_id && itemCount === 1"
                  type="button"
                  variant="outline"
                  size="sm"
                  class="h-9 shrink-0"
                  :disabled="visionLoading"
                  @click="handleVisionIdentify"
                >
                  <Loader2 v-if="visionLoading" class="mr-1 h-3.5 w-3.5 animate-spin" />
                  <Sparkles v-else class="mr-1 h-3.5 w-3.5 text-[hsl(var(--primary))]" />
                  AI 看图
                </Button>
              </div>
            </div>
          </div>

          <!-- 内嵌 TMDB 搜片小浮层 -->
          <div v-if="showTmdbSearch" class="rounded-xl border border-[hsl(var(--primary)/0.35)] bg-[hsl(var(--muted)/0.35)] p-3 space-y-2.5">
            <div class="flex gap-2">
              <Input
                v-model="tmdbQuery"
                placeholder="输入中文或英文片名搜 TMDB..."
                class="h-8 text-xs"
                @keyup.enter="handleTmdbSearch"
              />
              <Button type="button" size="sm" class="h-8" :disabled="tmdbSearching" @click="handleTmdbSearch">
                <Loader2 v-if="tmdbSearching" class="mr-1 h-3.5 w-3.5 animate-spin" />
                搜索
              </Button>
            </div>
            <div v-if="tmdbResults.length" class="max-h-44 overflow-y-auto divide-y divide-[hsl(var(--border)/0.5)] rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))]">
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
                      ({{ (m.release_date || m.first_air_date || '').slice(0, 4) || '未知' }})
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

          <!-- 片名 / 年份 / 季 / 集 / 集号偏移 / 分片与版本 -->
          <div class="grid gap-3 sm:grid-cols-4">
            <div class="sm:col-span-2">
              <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">规范片名</label>
              <Input v-model="form.title" placeholder="如：后会友期" class="h-9 text-xs" />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">年份</label>
              <Input v-model="form.year" type="number" placeholder="2026" class="h-9 text-xs" />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">分类目录（可选）</label>
              <Input v-model="form.category" placeholder="如：综艺" class="h-9 text-xs" />
            </div>
          </div>

          <div v-if="form.media_type === 'tv'" class="grid gap-3 sm:grid-cols-4">
            <div>
              <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">季号 (S)</label>
              <Input v-model="form.season" type="number" min="0" placeholder="1" class="h-9 text-xs" />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">
                {{ itemCount > 1 ? '起始集号 (自动递增)' : '集号 (E)' }}
              </label>
              <Input v-model="form.episode" type="number" min="1" placeholder="自动识别" class="h-9 text-xs" />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">集号偏移</label>
              <Input v-model="form.episode_offset" placeholder="-12 或 EP*2" class="h-9 text-xs font-mono" />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">上下/版本标签</label>
              <div class="flex gap-1">
                <Input v-model="form.part" placeholder="上/下" class="h-9 text-xs" />
                <Input v-model="form.version_tag" placeholder="加更版" class="h-9 text-xs" />
              </div>
            </div>
          </div>

          <!-- 联动选项与规则沉淀 -->
          <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] p-3 space-y-2 text-xs">
            <label v-if="isCloud" class="flex items-center gap-2 cursor-pointer">
              <input v-model="form.sync_strm" type="checkbox" class="h-3.5 w-3.5 accent-[hsl(var(--primary))]" />
              <span>云端整理后同步刷新目录缓存（防旧路径幽灵残留）</span>
            </label>
            <label v-else class="flex items-center gap-2 cursor-pointer">
              <input v-model="form.scrape_nfo" type="checkbox" class="h-3.5 w-3.5 accent-[hsl(var(--primary))]" />
              <span>本地媒体整理后标记需刮削 NFO / 海报</span>
            </label>
            <label class="flex items-center gap-2 cursor-pointer">
              <input
                v-model="form.save_as_identify_word"
                type="checkbox"
                :disabled="!form.tmdb_id"
                class="h-3.5 w-3.5 accent-[hsl(var(--primary))]"
              />
              <span :class="!form.tmdb_id ? 'text-[hsl(var(--muted-foreground))]' : ''">
                同时存为全局「片名纠正」直绑规则（需填写 TMDB ID，下次同类资源自动命中 0 Token）
              </span>
            </label>
          </div>

          <!-- 预览计划表 -->
          <div v-if="previewResult" class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] overflow-hidden">
            <div class="flex items-center justify-between border-b border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.4)] px-3.5 py-2 text-xs">
              <span class="font-semibold">Dry-Run 预览计划（{{ previewResult.total }} 项）</span>
              <span
                v-if="previewResult.conflict_count > 0"
                class="inline-flex items-center gap-1 rounded-full bg-amber-500/15 px-2 py-0.5 font-medium text-amber-700 dark:text-amber-300"
              >
                <AlertTriangle class="h-3 w-3" />
                {{ previewResult.conflict_count }} 项撞名/冲突将跳过
              </span>
              <span v-else class="inline-flex items-center gap-1 text-emerald-600 dark:text-emerald-400">
                <CheckCircle2 class="h-3.5 w-3.5" />
                零冲突
              </span>
            </div>
            <div class="max-h-60 divide-y divide-[hsl(var(--border)/0.5)] overflow-y-auto text-xs">
              <div
                v-for="(row, i) in previewResult.items"
                :key="i"
                class="px-3.5 py-2 space-y-0.5"
                :class="row.conflict ? 'bg-amber-500/8' : ''"
              >
                <div class="truncate text-[11px] text-[hsl(var(--muted-foreground))]">原：{{ row.origin_path || row.origin_name }}</div>
                <div class="flex items-center justify-between gap-2">
                  <span class="truncate font-medium text-[hsl(var(--foreground))]">新：{{ row.target_path }}</span>
                  <span
                    v-if="row.orig_episode && row.episode && row.orig_episode !== row.episode"
                    class="shrink-0 rounded bg-sky-500/15 px-1.5 py-0.5 font-mono text-[10px] text-sky-600 dark:text-sky-300"
                  >
                    E{{ String(row.orig_episode).padStart(2, '0') }} → E{{ String(row.episode).padStart(2, '0') }}
                  </span>
                </div>
                <div v-if="row.conflict" class="text-[11px] text-amber-600 dark:text-amber-400">⚠ {{ row.conflict_reason }}</div>
              </div>
            </div>
          </div>

          <!-- 执行结果 -->
          <div v-if="applyResult" class="rounded-xl border border-emerald-500/35 bg-emerald-500/8 p-3 text-xs space-y-1.5">
            <div class="font-semibold text-emerald-700 dark:text-emerald-300">
              执行完毕：成功 {{ applyResult.succeeded }} / 跳过 {{ applyResult.skipped }} / 失败 {{ applyResult.failed }}
            </div>
            <div v-for="(r, idx) in applyResult.results.slice(0, 12)" :key="idx" class="flex items-center justify-between gap-2 text-[11px]">
              <span class="truncate">{{ r.target_name || r.origin_name }}</span>
              <span
                class="shrink-0 font-medium"
                :class="r.status === 'success' ? 'text-emerald-600' : r.status === 'failed' ? 'text-rose-500' : 'text-amber-600'"
              >
                {{ r.message }}
              </span>
            </div>
          </div>
        </div>

        <!-- Footer -->
        <div class="flex items-center justify-between gap-2 border-t border-[hsl(var(--border))] px-5 py-3">
          <Button type="button" variant="outline" size="sm" @click="close">关闭</Button>
          <div class="flex items-center gap-2">
            <Button type="button" variant="outline" size="sm" :disabled="previewing || applying" @click="handlePreview">
              <Loader2 v-if="previewing" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
              <Eye v-else class="mr-1.5 h-3.5 w-3.5" />
              预览（Dry-Run）
            </Button>
            <Button type="button" size="sm" :disabled="applying || previewing" @click="handleApply">
              <Loader2 v-if="applying" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
              <Play v-else class="mr-1.5 h-3.5 w-3.5" />
              执行整理
            </Button>
          </div>
        </div>
      </div>
    </div>
  </Teleport>
</template>
