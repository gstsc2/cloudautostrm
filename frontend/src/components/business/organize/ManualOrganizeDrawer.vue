<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import {
  AlertTriangle,
  Check,
  CheckCircle2,
  ChevronRight,
  Cloud,
  Eye,
  Folder,
  FolderOpen,
  FolderTree,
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
import {
  applyManualOrganize,
  browseStorageDir,
  fetchManualOrganizeOptions,
  previewManualOrganize,
} from '@/api/organizeHub'
import { searchTMDB } from '@/api/media'
import { visionIdentifyPlanItem } from '@/api/monitorOrganize'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'
import type { TMDBBrief } from '@/types/media'
import type {
  ManualNamingPreset,
  ManualOrganizeApplyResult,
  ManualOrganizeItemInput,
  ManualOrganizeJobSnapshot,
  ManualOrganizeOptionsResponse,
  ManualOrganizePreviewResult,
  ManualVarietyExtraPolicy,
  ManualVarietyMode,
  OrganizeStorageKind,
  StorageEntryItem,
} from '@/types/organizeHub'

export interface ManualOrganizeContext {
  storage_kind: OrganizeStorageKind
  storage_label?: string
  source_key?: string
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
  (e: 'async-started', job: ManualOrganizeJobSnapshot): void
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
  naming_preset: 'global' as ManualNamingPreset,
  custom_tv_template: '',
  custom_movie_template: '',
  magic_regex_key: '$AUTO_MEDIA_TAGS',
  variety_mode: 'global' as ManualVarietyMode,
  variety_extra_policy: '' as ManualVarietyExtraPolicy,
  classify_by_type: false,
  classify_by_category: false,
  min_file_size_mb: 0 as number | string,
  sync_strm: true,
  scrape_nfo: true,
  save_as_identify_word: false,
  async_mode: false,
})

const optionsData = ref<ManualOrganizeOptionsResponse | null>(null)
const optionsLoaded = ref(false)

const previewing = ref(false)
const applying = ref(false)
const previewResult = ref<ManualOrganizePreviewResult | null>(null)
const applyResult = ref<ManualOrganizeApplyResult | null>(null)

// 内嵌目标目录选择器（零风控复用 browseStorageDir）
const showDirPicker = ref(false)
const pickerLoading = ref(false)
const pickerPath = ref('/')
const pickerBreadcrumbs = ref<Array<{ name: string; path: string }>>([])
const pickerDirs = ref<StorageEntryItem[]>([])

// 内嵌 TMDB 搜片小浮层
const showTmdbSearch = ref(false)
const tmdbQuery = ref('')
const tmdbSearching = ref(false)
const tmdbResults = ref<TMDBBrief[]>([])

// 单条 plan_item AI 看图识片
const visionLoading = ref(false)

const isCloud = computed(() => (props.context?.storage_kind || 'cloud') === 'cloud')
const itemCount = computed(() => props.context?.items?.length || 0)
const dirItemCount = computed(() => (props.context?.items || []).filter((i) => i.is_dir).length)
const hasDirItems = computed(() => dirItemCount.value > 0)

const effectiveSourceKey = computed(() => {
  if (props.context?.source_key) return props.context.source_key
  if (isCloud.value && props.context?.account_id) return `cloud:${props.context.account_id}`
  return ''
})

const filteredTargetPresets = computed(() => {
  const all = optionsData.value?.target_presets || []
  const kind = props.context?.storage_kind || 'cloud'
  const accId = props.context?.account_id
  const accName = (props.context?.account_name || '').trim()
  return all.filter((p) => {
    if (p.storage_kind !== kind) return false
    if (kind === 'cloud') {
      // 严格绑定当前云盘账号，严禁回退展示其他云盘的目标库，杜绝跨账号路径串台
      if (accId) return p.account_id === accId
      if (accName) return p.account_name === accName
      return false
    }
    return true
  })
})

const currentCloudDisplayName = computed(
  () => props.context?.account_name || props.context?.storage_label || '当前云盘',
)

const suspiciousLocalPathInCloud = computed(() => {
  if (!isCloud.value) return false
  const raw = form.target_root.trim()
  if (!raw) return false
  if (/^[A-Za-z]:[\\/]/.test(raw)) return true
  return /^\/(?:vol\d+|mnt|media\/strm|home|Users|app|var|etc|tmp|opt|srv|root)(?:\/|$)/i.test(raw)
})

const targetPresetSelectValue = computed(() => {
  const tr = form.target_root.trim()
  if (!tr) return ''
  return filteredTargetPresets.value.some((p) => p.path === tr) ? tr : '__custom__'
})

const magicRegexRules = computed(() => optionsData.value?.magic_regex_rules || [])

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

const shouldRunAsync = computed(() => {
  if (form.async_mode) return true
  if (previewResult.value?.recommend_async) return true
  if (hasDirItems.value && !previewResult.value) return true
  return (previewResult.value?.total ?? itemCount.value) > (optionsData.value?.auto_async_threshold ?? 15)
})

async function ensureOptionsLoaded() {
  if (optionsLoaded.value) return
  try {
    optionsData.value = await fetchManualOrganizeOptions()
    optionsLoaded.value = true
    if (optionsData.value.magic_regex_rules.length && !form.magic_regex_key) {
      form.magic_regex_key = optionsData.value.magic_regex_rules[0].key
    }
  } catch {
    // 忽略次要配置加载失败，不影响手填
  }
}

watch(
  () => [props.open, props.context],
  ([isOpen]) => {
    if (!isOpen || !props.context) return
    void ensureOptionsLoaded()
    form.action = 'auto'
    form.target_root = props.context.target_root || ''
    form.media_type = props.context.media_type === 'movie' ? 'movie' : 'tv'
    form.title = props.context.title || ''
    form.year = props.context.year ?? ''
    form.season = props.context.season ?? ''
    form.episode = props.context.items.length === 1 && !props.context.items[0]?.is_dir ? (props.context.episode ?? '') : ''
    form.episode_offset = ''
    form.part = ''
    form.version_tag = ''
    form.tmdb_id = props.context.tmdb_id ?? ''
    form.category = props.context.category || ''
    form.naming_preset = 'global'
    form.custom_tv_template = ''
    form.custom_movie_template = ''
    form.magic_regex_key = '$AUTO_MEDIA_TAGS'
    form.variety_mode = 'global'
    form.variety_extra_policy = ''
    form.classify_by_type = false
    form.classify_by_category = false
    form.min_file_size_mb = 0
    form.sync_strm = true
    form.scrape_nfo = true
    form.save_as_identify_word = false
    form.async_mode = props.context.items.some((i) => i.is_dir) || props.context.items.length > 15
    previewResult.value = null
    applyResult.value = null
    showDirPicker.value = false
    showTmdbSearch.value = false
    tmdbQuery.value = props.context.title || inferTitleFromFirstItem(props.context.items)
    tmdbResults.value = []
  },
  { immediate: true },
)

function inferTitleFromFirstItem(items: ManualOrganizeItemInput[]): string {
  const first = items[0]
  if (!first) return ''
  const raw = first.name || first.origin_name || first.path || ''
  const leaf = raw.replace(/\\/g, '/').split('/').filter(Boolean).pop() || ''
  return leaf.replace(/\.[a-z0-9]{2,5}$/i, '').replace(/\s*\(\d{4}\)\s*$/, '').trim()
}

async function openDirPicker() {
  if (!effectiveSourceKey.value) {
    toast.info('当前上下文未绑定存储源，请直接下拉选择预设或手动输入路径')
    return
  }
  showDirPicker.value = !showDirPicker.value
  if (showDirPicker.value) {
    const startPath = suspiciousLocalPathInCloud.value ? '/' : (form.target_root.trim() || (isCloud.value ? '/' : ''))
    await loadPickerDir(startPath, true)
  }
}

async function loadPickerDir(targetPath: string, fallbackToRoot = false) {
  if (!effectiveSourceKey.value) return
  pickerLoading.value = true
  try {
    const res = await browseStorageDir({
      source_key: effectiveSourceKey.value,
      path: targetPath,
      refresh: false,
    })
    pickerPath.value = res.path
    pickerBreadcrumbs.value = res.breadcrumbs || []
    pickerDirs.value = (res.items || []).filter((e) => e.is_dir)
  } catch (err) {
    const rootFallback = isCloud.value ? '/' : ''
    if (fallbackToRoot && targetPath !== rootFallback) {
      try {
        const res = await browseStorageDir({
          source_key: effectiveSourceKey.value,
          path: rootFallback,
          refresh: false,
        })
        pickerPath.value = res.path
        pickerBreadcrumbs.value = res.breadcrumbs || []
        pickerDirs.value = (res.items || []).filter((e) => e.is_dir)
        return
      } catch {
        // 交由下方错误提示处理
      }
    }
    toast.error(extractErrorMessage(err, '读取目录失败'))
  } finally {
    pickerLoading.value = false
  }
}

function confirmPickDir(pathVal?: string) {
  form.target_root = pathVal ?? pickerPath.value
  showDirPicker.value = false
  toast.success(`已选定目标目录：${form.target_root || '自动（原地）'}`)
}

function buildPayload(useAsync = false) {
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
    naming_preset: form.naming_preset,
    custom_tv_template: form.naming_preset === 'custom' ? form.custom_tv_template.trim() : '',
    custom_movie_template: form.naming_preset === 'custom' ? form.custom_movie_template.trim() : '',
    magic_regex_key: form.naming_preset === 'magic_regex' ? form.magic_regex_key.trim() : '',
    variety_mode: form.media_type === 'tv' ? form.variety_mode : 'global',
    variety_extra_policy: form.media_type === 'tv' ? form.variety_extra_policy : '',
    classify_by_type: form.classify_by_type,
    classify_by_category: form.classify_by_category,
    min_file_size_mb: Math.max(0, Number(form.min_file_size_mb || 0)),
    sync_strm: form.sync_strm,
    scrape_nfo: form.scrape_nfo,
    save_as_identify_word: form.save_as_identify_word,
    async_mode: useAsync,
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
  const payload = buildPayload(false)
  if (!payload) return
  previewing.value = true
  applyResult.value = null
  try {
    const res = await previewManualOrganize(payload)
    previewResult.value = res
    if (res.recommend_async) {
      form.async_mode = true
    }
  } catch (err) {
    toast.error(extractErrorMessage(err, '生成整理预览失败'))
  } finally {
    previewing.value = false
  }
}

async function handleApply() {
  const useAsync = shouldRunAsync.value
  const payload = buildPayload(useAsync)
  if (!payload) return
  applying.value = true
  try {
    const res = await applyManualOrganize(payload)
    if (res.async && res.job) {
      toast.success('已转入后台异步整理，可在页面顶部实时查看进度或安全停止')
      emit('async-started', res.job)
      emit('update:open', false)
      return
    }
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
            <div class="flex flex-wrap items-center gap-2">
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
                <template v-if="hasDirItems">含 {{ dirItemCount }} 个文件夹 · 将自动递归展开</template>
                <template v-else>共 {{ itemCount }} 项</template>
              </span>
            </div>
            <p class="mt-0.5 truncate text-xs text-[hsl(var(--muted-foreground))]">
              {{ context.items[0]?.origin_path || context.items[0]?.path || context.items[0]?.name }}
              <template v-if="itemCount > 1"> 等 {{ itemCount }} 项</template>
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
          <!-- 1. 整理方式 & 可视化目标路径选择 -->
          <div class="grid gap-3 sm:grid-cols-3">
            <div>
              <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">整理方式</label>
              <select
                v-model="form.action"
                class="h-9 w-full rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs"
              >
                <option v-for="opt in actionOptions" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
              </select>
            </div>
            <div class="sm:col-span-2">
              <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">
                {{
                  isCloud
                    ? `目的路径（严格绑定「${currentCloudDisplayName}」云盘内路径，留空原地整理）`
                    : '目的路径（仅限已授权本地目录，留空原地整理）'
                }}
              </label>
              <div class="flex gap-1.5">
                <select
                  class="h-9 w-36 shrink-0 rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs"
                  :value="targetPresetSelectValue"
                  @change="(e) => { const v = (e.target as HTMLSelectElement).value; if (v !== '__custom__') form.target_root = v }"
                >
                  <option value="">自动（原地）</option>
                  <option v-for="preset in filteredTargetPresets" :key="preset.path" :value="preset.path">
                    {{ preset.label }}
                  </option>
                  <option value="__custom__">自定义路径</option>
                </select>
                <Input
                  v-model="form.target_root"
                  :placeholder="isCloud ? `留空原地整理，或点右侧「选目录」选「${currentCloudDisplayName}」目录` : '留空原地整理，或点右侧「选目录」选本地目录'"
                  class="h-9 min-w-0 flex-1 text-xs"
                />
                <Button
                  v-if="effectiveSourceKey"
                  type="button"
                  variant="outline"
                  size="sm"
                  class="h-9 shrink-0 px-2.5 text-xs"
                  :title="isCloud ? `浏览「${currentCloudDisplayName}」云盘目录树选择目标路径` : '浏览授权本地目录树选择目标路径'"
                  @click="openDirPicker"
                >
                  <FolderTree class="mr-1 h-3.5 w-3.5" />
                  选目录
                </Button>
              </div>
              <div
                v-if="suspiciousLocalPathInCloud"
                class="mt-1.5 flex items-start justify-between gap-2 rounded-lg border border-amber-500/40 bg-amber-500/10 px-2.5 py-1.5 text-[11px] text-amber-800 dark:text-amber-200"
              >
                <div class="flex items-start gap-1.5 min-w-0">
                  <AlertTriangle class="mt-0.5 h-3.5 w-3.5 shrink-0" />
                  <span>
                    检测到疑似本地/宿主机路径：当前仅在「{{ currentCloudDisplayName }}」云盘内移动，不会写入本地磁盘；若直接执行会在云盘内新建同名目录，建议改用「选目录」选择云盘真实路径。
                  </span>
                </div>
                <button
                  type="button"
                  class="shrink-0 rounded border border-amber-500/40 px-1.5 py-0.5 font-medium hover:bg-amber-500/15 cursor-pointer"
                  @click="form.target_root = ''; openDirPicker()"
                >
                  改选云盘目录
                </button>
              </div>
            </div>
          </div>

          <!-- 内嵌可视化目录树选择器 -->
          <div
            v-if="showDirPicker"
            class="rounded-xl border border-[hsl(var(--primary)/0.35)] bg-[hsl(var(--muted)/0.3)] p-3 space-y-2.5 text-xs"
          >
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="flex flex-wrap items-center gap-1 text-[11px]">
                <FolderOpen class="h-3.5 w-3.5 text-amber-500" />
                <template v-for="(crumb, idx) in pickerBreadcrumbs" :key="crumb.path">
                  <ChevronRight v-if="idx > 0" class="h-3 w-3 text-[hsl(var(--muted-foreground))]" />
                  <button
                    type="button"
                    class="rounded px-1 py-0.5 hover:bg-[hsl(var(--accent))] cursor-pointer"
                    :class="idx === pickerBreadcrumbs.length - 1 ? 'font-semibold text-[hsl(var(--foreground))]' : 'text-[hsl(var(--muted-foreground))]'"
                    @click="loadPickerDir(crumb.path)"
                  >
                    {{ crumb.name }}
                  </button>
                </template>
              </div>
              <div class="flex items-center gap-1.5">
                <Button type="button" size="sm" class="h-7 px-2.5 text-[11px]" @click="confirmPickDir()">
                  <Check class="mr-1 h-3 w-3" />
                  选中此目录
                </Button>
                <button
                  type="button"
                  class="rounded p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] cursor-pointer"
                  @click="showDirPicker = false"
                >
                  <X class="h-3.5 w-3.5" />
                </button>
              </div>
            </div>

            <div v-if="pickerLoading" class="flex items-center justify-center py-6 text-[hsl(var(--muted-foreground))]">
              <Loader2 class="mr-1.5 h-3.5 w-3.5 animate-spin" />
              加载目录中...
            </div>
            <div
              v-else-if="!pickerDirs.length"
              class="rounded-lg border border-dashed border-[hsl(var(--border))] py-4 text-center text-[11px] text-[hsl(var(--muted-foreground))]"
            >
              当前目录下无子文件夹，可直接点击右上角「选中此目录」
            </div>
            <div
              v-else
              class="max-h-40 divide-y divide-[hsl(var(--border)/0.5)] overflow-y-auto rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))]"
            >
              <div
                v-for="d in pickerDirs"
                :key="d.path"
                class="flex items-center justify-between gap-2 px-3 py-1.5 hover:bg-[hsl(var(--accent))]"
              >
                <button
                  type="button"
                  class="flex min-w-0 flex-1 items-center gap-2 text-left cursor-pointer"
                  @click="loadPickerDir(d.path)"
                >
                  <Folder class="h-3.5 w-3.5 shrink-0 text-amber-500" />
                  <span class="truncate">{{ d.name }}</span>
                </button>
                <button
                  type="button"
                  class="shrink-0 rounded border border-[hsl(var(--border))] px-2 py-0.5 text-[10px] hover:bg-[hsl(var(--primary))] hover:text-[hsl(var(--primary-foreground))] cursor-pointer"
                  @click="confirmPickDir(d.path)"
                >
                  选用
                </button>
              </div>
            </div>
          </div>

          <!-- 2. 类型 / TMDB ID + 内嵌搜片 + AI 看图识片 -->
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
              <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">TMDB ID（可选强锁定，留空自动识别）</label>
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

          <!-- 3. 本次命名模板 & 综艺编集策略（独立于全局配置，可按次自由切换） -->
          <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.22)] p-3 space-y-3">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <span class="text-xs font-semibold text-[hsl(var(--foreground))]">本次命名模板与综艺编集策略</span>
              <span v-if="optionsData?.global_naming" class="truncate text-[11px] text-[hsl(var(--muted-foreground))]">
                全局默认：{{ form.media_type === 'movie' ? optionsData.global_naming.movie_file : optionsData.global_naming.tv_file }}
              </span>
            </div>

            <div class="grid gap-3 sm:grid-cols-2">
              <div>
                <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">输出命名模板</label>
                <select
                  v-model="form.naming_preset"
                  class="h-9 w-full rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs"
                >
                  <option value="global">跟随全局命名配置</option>
                  <option value="standard">标准简洁（片名.S01E01）</option>
                  <option value="multi_version">MP 自动多版本（保留 4K·HDR·杜比·帧率）</option>
                  <option value="magic_regex">使用 $魔法正则规则</option>
                  <option value="custom">本次自定义模板</option>
                </select>
              </div>

              <div v-if="form.media_type === 'tv'">
                <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">综艺编集模式</label>
                <select
                  v-model="form.variety_mode"
                  class="h-9 w-full rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs"
                >
                  <option value="global">跟随全局 / 常规剧集命名</option>
                  <option value="date_seq">按发布时间顺序独立编集（推荐综艺上下集/加更）</option>
                  <option value="slot">Emby 4 位槽位（同日多版本不撞集）</option>
                  <option value="keep_name">仅移目录、保留原文件名</option>
                </select>
              </div>
            </div>

            <div v-if="form.naming_preset === 'magic_regex'" class="grid gap-2">
              <label class="text-xs font-medium text-[hsl(var(--foreground))]">选择 $魔法正则规则</label>
              <select
                v-model="form.magic_regex_key"
                class="h-9 w-full rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs"
              >
                <option v-for="rule in magicRegexRules" :key="rule.key" :value="rule.key">
                  {{ rule.key }} — {{ rule.label }}
                </option>
                <option v-if="!magicRegexRules.length" value="$AUTO_MEDIA_TAGS">$AUTO_MEDIA_TAGS — 自动多版本</option>
              </select>
            </div>

            <div v-if="form.naming_preset === 'custom'" class="grid gap-2.5 sm:grid-cols-2">
              <div>
                <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">剧集文件名模板</label>
                <Input
                  v-model="form.custom_tv_template"
                  placeholder="{title}.S{season}E{episode}.{media_tags}{ext}"
                  class="h-9 font-mono text-xs"
                />
              </div>
              <div>
                <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">电影文件名模板</label>
                <Input
                  v-model="form.custom_movie_template"
                  placeholder="{title_dot}.{year}.{media_tags}{ext}"
                  class="h-9 font-mono text-xs"
                />
              </div>
            </div>

            <div v-if="form.media_type === 'tv' && form.variety_mode !== 'global'" class="grid gap-2 sm:grid-cols-2">
              <div>
                <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">加更 / 先导 / 彩蛋去向</label>
                <select
                  v-model="form.variety_extra_policy"
                  class="h-9 w-full rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs"
                >
                  <option value="">跟随全局默认</option>
                  <option value="same_season">与正片放同一季（顺序排列）</option>
                  <option value="season00">单独归入 Season 00 特别篇</option>
                  <option value="exclude">跳过衍生片段（不移动不改名）</option>
                </select>
              </div>
              <div class="flex items-end text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                按发布时间顺序编集会自动识别先导片、第 N 期上/下、加更、还有加更、超前彩蛋并去重排号。
              </div>
            </div>
          </div>

          <!-- 4. 片名 / 年份 / 分类 / 最小文件大小 -->
          <div class="grid gap-3 sm:grid-cols-4">
            <div class="sm:col-span-2">
              <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">规范片名（留空自动识别）</label>
              <Input v-model="form.title" placeholder="如：现在就出发" class="h-9 text-xs" />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">年份</label>
              <Input v-model="form.year" type="number" placeholder="2026" class="h-9 text-xs" />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">最小文件 (MB)</label>
              <Input v-model="form.min_file_size_mb" type="number" min="0" placeholder="0 表示不限" class="h-9 text-xs" />
            </div>
          </div>

          <div v-if="form.media_type === 'tv'" class="grid gap-3 sm:grid-cols-4">
            <div>
              <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">季号 (S)</label>
              <Input v-model="form.season" type="number" min="0" placeholder="自动识别" class="h-9 text-xs" />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">
                {{ itemCount > 1 || hasDirItems ? '起始集号 (递增)' : '集号 (E)' }}
              </label>
              <Input v-model="form.episode" type="number" min="1" placeholder="自动识别" class="h-9 text-xs" />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">集号偏移</label>
              <Input v-model="form.episode_offset" placeholder="-12 或 EP*2" class="h-9 text-xs font-mono" />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">指定 Part / 版本</label>
              <div class="flex gap-1">
                <Input v-model="form.part" placeholder="上/下" class="h-9 text-xs" />
                <Input v-model="form.version_tag" placeholder="加更版" class="h-9 text-xs" />
              </div>
            </div>
          </div>

          <!-- 5. 分类与联动开关（对齐 MP v2） -->
          <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] p-3 space-y-2.5 text-xs">
            <div class="grid gap-2 sm:grid-cols-2">
              <label class="flex items-center gap-2 cursor-pointer">
                <input v-model="form.classify_by_type" type="checkbox" class="h-3.5 w-3.5 accent-[hsl(var(--primary))]" />
                <span>按类型分类（自动加「电影 / 电视剧」子目录）</span>
              </label>
              <label class="flex items-center gap-2 cursor-pointer">
                <input v-model="form.classify_by_category" type="checkbox" class="h-3.5 w-3.5 accent-[hsl(var(--primary))]" />
                <span>按类别分类（按二级分类规则自动归类并去套娃）</span>
              </label>
              <label v-if="isCloud" class="flex items-center gap-2 cursor-pointer">
                <input v-model="form.sync_strm" type="checkbox" class="h-3.5 w-3.5 accent-[hsl(var(--primary))]" />
                <span>云端整理后同步刷新缓存与 STRM</span>
              </label>
              <label v-else class="flex items-center gap-2 cursor-pointer">
                <input v-model="form.scrape_nfo" type="checkbox" class="h-3.5 w-3.5 accent-[hsl(var(--primary))]" />
                <span>整理完成后自动刮削本地 NFO / 海报</span>
              </label>
              <label class="flex items-center gap-2 cursor-pointer">
                <input v-model="form.async_mode" type="checkbox" class="h-3.5 w-3.5 accent-[hsl(var(--primary))]" />
                <span>后台异步执行（顶栏进度条 + 可安全停止）</span>
              </label>
            </div>

            <div class="grid gap-2 sm:grid-cols-2 items-center border-t border-[hsl(var(--border)/0.6)] pt-2">
              <div>
                <Input v-model="form.category" placeholder="手动指定分类目录（可选，如：综艺）" class="h-8 text-xs" />
              </div>
              <label class="flex items-center gap-2 cursor-pointer">
                <input
                  v-model="form.save_as_identify_word"
                  type="checkbox"
                  :disabled="!form.tmdb_id"
                  class="h-3.5 w-3.5 accent-[hsl(var(--primary))]"
                />
                <span :class="!form.tmdb_id ? 'text-[hsl(var(--muted-foreground))]' : ''">
                  同时存为「片名纠正」直绑规则
                </span>
              </label>
            </div>
          </div>

          <!-- 6. 预览计划表 -->
          <div v-if="previewResult" class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] overflow-hidden">
            <div class="flex flex-wrap items-center justify-between gap-2 border-b border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.4)] px-3.5 py-2 text-xs">
              <div class="flex flex-wrap items-center gap-2">
                <span class="font-semibold">Dry-Run 预览计划（{{ previewResult.total }} 个视频）</span>
                <span v-if="previewResult.expanded_dir_count" class="rounded bg-sky-500/15 px-1.5 py-0.5 text-[10px] text-sky-700 dark:text-sky-300">
                  已展开 {{ previewResult.expanded_dir_count }} 个目录
                </span>
                <span v-if="previewResult.filtered_small_count" class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
                  过滤小文件 {{ previewResult.filtered_small_count }}
                </span>
                <span v-if="previewResult.excluded_count" class="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] text-amber-700 dark:text-amber-300">
                  跳过衍生 {{ previewResult.excluded_count }}
                </span>
              </div>
              <span
                v-if="previewResult.conflict_count > 0"
                class="inline-flex items-center gap-1 rounded-full bg-amber-500/15 px-2 py-0.5 font-medium text-amber-700 dark:text-amber-300"
              >
                <AlertTriangle class="h-3 w-3" />
                {{ previewResult.conflict_count }} 项撞名将跳过
              </span>
              <span v-else class="inline-flex items-center gap-1 text-emerald-600 dark:text-emerald-400">
                <CheckCircle2 class="h-3.5 w-3.5" />
                零冲突
              </span>
            </div>
            <div class="max-h-64 divide-y divide-[hsl(var(--border)/0.5)] overflow-y-auto text-xs">
              <div
                v-for="(row, i) in previewResult.items"
                :key="i"
                class="px-3.5 py-2 space-y-0.5"
                :class="row.conflict ? 'bg-amber-500/8' : row.excluded ? 'opacity-60' : ''"
              >
                <div class="truncate text-[11px] text-[hsl(var(--muted-foreground))]">原：{{ row.origin_path || row.origin_name }}</div>
                <div class="flex items-center justify-between gap-2">
                  <span class="truncate font-medium text-[hsl(var(--foreground))]">
                    {{ row.excluded ? '跳过：' + (row.excluded_reason || '按策略排除') : '新：' + row.target_path }}
                  </span>
                  <span
                    v-if="!row.excluded && row.orig_episode && row.episode && row.orig_episode !== row.episode"
                    class="shrink-0 rounded bg-sky-500/15 px-1.5 py-0.5 font-mono text-[10px] text-sky-600 dark:text-sky-300"
                  >
                    E{{ String(row.orig_episode).padStart(2, '0') }} → E{{ String(row.episode).padStart(2, '0') }}
                  </span>
                </div>
                <div v-if="row.conflict" class="text-[11px] text-amber-600 dark:text-amber-400">⚠ {{ row.conflict_reason }}</div>
              </div>
            </div>
          </div>

          <!-- 7. 同步执行结果 -->
          <div v-if="applyResult" class="rounded-xl border border-emerald-500/35 bg-emerald-500/8 p-3 text-xs space-y-1.5">
            <div class="font-semibold text-emerald-700 dark:text-emerald-300">
              执行完毕：成功 {{ applyResult.succeeded }} / 跳过 {{ applyResult.skipped }} / 失败 {{ applyResult.failed }}
              <span v-if="applyResult.batch_id" class="ml-1 font-mono text-[11px] opacity-80">（批次 #{{ applyResult.batch_id }}，支持随时回滚）</span>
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
        <div class="flex flex-wrap items-center justify-between gap-2 border-t border-[hsl(var(--border))] px-5 py-3">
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
              {{ shouldRunAsync ? '后台异步整理' : '执行整理' }}
            </Button>
          </div>
        </div>
      </div>
    </div>
  </Teleport>
</template>
