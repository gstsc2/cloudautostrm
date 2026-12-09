<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { useQuery } from '@tanstack/vue-query'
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
  fetchStorageSources,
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
  ManualOrganizeItemOverride,
  ManualOrganizeJobSnapshot,
  ManualOrganizeOptionsResponse,
  ManualOrganizePlanRow,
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
const router = useRouter()

const initialFormSnapshot = ref('')
const dirtyConfirmOpen = ref(false)
const actionError = ref<{ message: string; fixLabel?: string; fixPath?: string } | null>(null)

function serializeForm(): string {
  return JSON.stringify(form)
}

const isDirty = computed(() => {
  if (!props.open || !initialFormSnapshot.value) return false
  return serializeForm() !== initialFormSnapshot.value
})

function resolveQuickFix(msg: string): { fixLabel?: string; fixPath?: string } {
  const s = String(msg || '')
  if (/TMDB|tmdb|API\s*Key|api_key/i.test(s)) {
    return { fixLabel: '去配置 TMDB Key', fixPath: '/settings?section=engines&sub=tmdb' }
  }
  if (/AI|大模型|OpenAI|LLM|看图|视觉/i.test(s)) {
    return { fixLabel: '去配置 AI 模型', fixPath: '/settings?section=ai' }
  }
  if (/Cookie|cookie|登录|过期|失效|Token|token|鉴权|未授权|401|账号/i.test(s)) {
    return { fixLabel: '去重新登录网盘', fixPath: '/drives' }
  }
  if (/STRM|strm/i.test(s)) {
    return { fixLabel: '去检查 STRM 设置', fixPath: '/drives/strm' }
  }
  return {}
}

function setActionError(err: unknown, fallback: string) {
  const msg = extractErrorMessage(err, fallback)
  actionError.value = { message: msg, ...resolveQuickFix(msg) }
  toast.error(msg)
}

function jumpToQuickFix(path?: string) {
  if (!path) return
  dirtyConfirmOpen.value = false
  emit('update:open', false)
  void router.push(path)
}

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
  variety_mode: 'global' as ManualVarietyMode,
  variety_extra_policy: '' as ManualVarietyExtraPolicy,
  exclude_keywords_text: '',
  tmdb_season_skip_unmatched: false,
  classify_by_type: false,
  classify_by_category: false,
  min_file_size_mb: 0 as number | string,
  sync_strm: true,
  scrape_nfo: true,
  save_as_identify_word: false,
  async_mode: false,
})

const { data: optionsQueryData, refetch: refetchOptions } = useQuery({
  queryKey: ['manual-organize', 'options'],
  queryFn: () => fetchManualOrganizeOptions(),
  enabled: computed(() => props.open),
})
const optionsData = computed<ManualOrganizeOptionsResponse | null>(() => optionsQueryData.value ?? null)
const customNamingTemplates = computed(() => optionsData.value?.custom_naming_templates || [])
const selectedNamingOption = ref<string>('global')

function handleNamingOptionChange(event: Event) {
  const val = String((event.target as HTMLSelectElement).value || 'global')
  selectedNamingOption.value = val
  if (val.startsWith('tpl:')) {
    const tplId = val.slice(4)
    const tpl = customNamingTemplates.value.find((item) => item.id === tplId)
    form.naming_preset = 'custom'
    if (tpl) {
      form.custom_tv_template = tpl.tv_template
      form.custom_movie_template = tpl.movie_template
    }
    return
  }
  form.naming_preset = val as ManualNamingPreset
}

const previewing = ref(false)
const applying = ref(false)
const previewResult = ref<ManualOrganizePreviewResult | null>(null)
const applyResult = ref<ManualOrganizeApplyResult | null>(null)
const itemOverrides = ref<Record<string, ManualOrganizeItemOverride>>({})
const editingOverridePath = ref<string | null>(null)
const editOverrideSeason = ref<string>('')
const editOverrideEpisode = ref<string>('')

const adoptableConfirmRows = computed(() =>
  (previewResult.value?.items || []).filter(
    (r) => r.needs_confirm && r.candidate_season !== null && r.candidate_season !== undefined && r.candidate_episode !== null && r.candidate_episode !== undefined,
  ),
)
const confirmedOverrideCount = computed(() => Object.keys(itemOverrides.value).length)

function formatSeBadge(season: number | null | undefined, episode: number | null | undefined): string {
  const s = Number(season ?? 0)
  const e = Number(episode ?? 0)
  return `S${String(s).padStart(2, '0')}E${String(e).padStart(s === 0 && e >= 100 ? 3 : 2, '0')}`
}

async function confirmCandidateRow(row: ManualOrganizePlanRow) {
  if (!row.origin_path) return
  if (row.candidate_season == null || row.candidate_episode == null) return
  itemOverrides.value = {
    ...itemOverrides.value,
    [row.origin_path]: {
      origin_path: row.origin_path,
      confirm: true,
      season: row.candidate_season,
      episode: row.candidate_episode,
    },
  }
  editingOverridePath.value = null
  await handlePreview()
}

async function confirmAllCandidates() {
  const rows = adoptableConfirmRows.value
  if (!rows.length) return
  const next = { ...itemOverrides.value }
  for (const row of rows) {
    if (!row.origin_path || row.candidate_season == null || row.candidate_episode == null) continue
    next[row.origin_path] = {
      origin_path: row.origin_path,
      confirm: true,
      season: row.candidate_season,
      episode: row.candidate_episode,
    }
  }
  itemOverrides.value = next
  editingOverridePath.value = null
  await handlePreview()
}

async function clearAllConfirmOverrides() {
  itemOverrides.value = {}
  editingOverridePath.value = null
  await handlePreview()
}

async function revokeRowOverride(originPath: string) {
  if (!originPath || !itemOverrides.value[originPath]) return
  const next = { ...itemOverrides.value }
  delete next[originPath]
  itemOverrides.value = next
  await handlePreview()
}

function openInlineOverride(row: ManualOrganizePlanRow) {
  editingOverridePath.value = row.origin_path
  const initS = row.candidate_season ?? row.season ?? 1
  const initE = row.candidate_episode ?? row.episode ?? 1
  editOverrideSeason.value = String(initS)
  editOverrideEpisode.value = String(initE)
}

async function submitInlineOverride(row: ManualOrganizePlanRow) {
  const rawS = String(editOverrideSeason.value ?? '').trim()
  const rawE = String(editOverrideEpisode.value ?? '').trim()
  if (rawS === '' || rawE === '') {
    toast.error('请同时填写季号（0-99）与集号（1-9999）')
    return
  }
  const s = Number(rawS)
  const e = Number(rawE)
  if (!Number.isInteger(s) || s < 0 || s > 99 || !Number.isInteger(e) || e < 1 || e > 9999) {
    toast.error('请输入合法的季号（0-99）与集号（1-9999）')
    return
  }
  itemOverrides.value = {
    ...itemOverrides.value,
    [row.origin_path]: {
      origin_path: row.origin_path,
      confirm: true,
      season: s,
      episode: e,
    },
  }
  editingOverridePath.value = null
  await handlePreview()
}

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

// 保留关闭过渡期间的展示上下文，防止收起动画中途内容闪烁消失
const displayContext = ref<ManualOrganizeContext | null>(props.context)
const resolvedSourceKey = ref('')

const activeCtx = computed(() => props.context ?? displayContext.value)
const isCloud = computed(() => (activeCtx.value?.storage_kind || 'cloud') === 'cloud')
const itemCount = computed(() => activeCtx.value?.items?.length || 0)
const dirItemCount = computed(() => (activeCtx.value?.items || []).filter((i) => i.is_dir).length)
const hasDirItems = computed(() => dirItemCount.value > 0)

const effectiveSourceKey = computed(() => {
  if (activeCtx.value?.source_key) return activeCtx.value.source_key
  if (resolvedSourceKey.value) return resolvedSourceKey.value
  if (isCloud.value && activeCtx.value?.account_id) return `account:${activeCtx.value.account_id}`
  return ''
})

const canPickDir = computed(() => Boolean(effectiveSourceKey.value || activeCtx.value?.account_name || !isCloud.value))

const currentCloudDisplayName = computed(
  () => activeCtx.value?.account_name || activeCtx.value?.storage_label || '当前云盘',
)

const suspiciousLocalPathInCloud = computed(() => {
  if (!isCloud.value) return false
  const raw = form.target_root.trim()
  if (!raw) return false
  if (/^[A-Za-z]:[\\/]/.test(raw)) return true
  return /^\/(?:vol\d+|mnt|media\/strm|home|Users|app|var|etc|tmp|opt|srv|root)(?:\/|$)/i.test(raw)
})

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
  try {
    await refetchOptions()
  } catch {
    // 忽略次要配置加载失败，不影响手填
  }
}

watch(
  () => [props.open, props.context] as const,
  ([isOpen, ctx]) => {
    if (!isOpen || !ctx) return
    displayContext.value = ctx
    resolvedSourceKey.value = ''
    void ensureOptionsLoaded()
    form.action = 'auto'
    form.target_root = ctx.target_root || ''
    form.media_type = ctx.media_type === 'movie' ? 'movie' : 'tv'
    form.title = ctx.title || ''
    form.year = ctx.year ?? ''
    form.season = ctx.season ?? ''
    form.episode = ctx.items.length === 1 && !ctx.items[0]?.is_dir ? (ctx.episode ?? '') : ''
    form.episode_offset = ''
    form.part = ''
    form.version_tag = ''
    form.tmdb_id = ctx.tmdb_id ?? ''
    form.category = ctx.category || ''
    form.naming_preset = 'global'
    selectedNamingOption.value = 'global'
    form.custom_tv_template = ''
    form.custom_movie_template = ''
    form.variety_mode = 'global'
    form.variety_extra_policy = ''
    form.exclude_keywords_text = ''
    form.tmdb_season_skip_unmatched = false
    form.classify_by_type = false
    form.classify_by_category = false
    form.min_file_size_mb = 0
    form.sync_strm = true
    form.scrape_nfo = true
    form.save_as_identify_word = false
    form.async_mode = ctx.items.some((i) => i.is_dir) || ctx.items.length > 15
    previewResult.value = null
    applyResult.value = null
    itemOverrides.value = {}
    editingOverridePath.value = null
    showDirPicker.value = false
    showTmdbSearch.value = false
    tmdbQuery.value = ctx.title || inferTitleFromFirstItem(ctx.items)
    tmdbResults.value = []
    actionError.value = null
    dirtyConfirmOpen.value = false
    initialFormSnapshot.value = serializeForm()
  },
  { immediate: true },
)

watch(
  [() => form.tmdb_id, () => form.variety_mode],
  () => {
    itemOverrides.value = {}
    editingOverridePath.value = null
  },
)

function inferTitleFromFirstItem(items: ManualOrganizeItemInput[]): string {
  const first = items[0]
  if (!first) return ''
  const raw = first.name || first.origin_name || first.path || ''
  const leaf = raw.replace(/\\/g, '/').split('/').filter(Boolean).pop() || ''
  return leaf.replace(/\.[a-z0-9]{2,5}$/i, '').replace(/\s*\(\d{4}\)\s*$/, '').trim()
}

async function resolvePickerSourceKey(): Promise<string> {
  if (effectiveSourceKey.value) return effectiveSourceKey.value
  const ctx = activeCtx.value
  if (!ctx) return ''
  try {
    const sources = await fetchStorageSources()
    if (isCloud.value) {
      const matched = sources.find(
        (s) =>
          s.storage_kind === 'cloud' &&
          ((ctx.account_id && s.account_id === ctx.account_id) ||
            (ctx.account_name && s.account_name === ctx.account_name)),
      )
      if (matched) {
        resolvedSourceKey.value = matched.source_key
        return matched.source_key
      }
    } else {
      const locals = sources.filter((s) => s.storage_kind === 'local')
      const probePath = (form.target_root.trim() || ctx.items[0]?.path || '').replace(/\\/g, '/')
      const matched =
        locals.find((s) => probePath && probePath.startsWith(s.root_path.replace(/\\/g, '/'))) || locals[0]
      if (matched) {
        resolvedSourceKey.value = matched.source_key
        return matched.source_key
      }
    }
  } catch {
    // 交由外层提示处理
  }
  return ''
}

async function openDirPicker() {
  if (showDirPicker.value) {
    showDirPicker.value = false
    return
  }
  const sourceKey = await resolvePickerSourceKey()
  if (!sourceKey) {
    toast.info('当前上下文未绑定可浏览的存储源，请直接输入目的路径')
    return
  }
  showDirPicker.value = true
  const startPath = suspiciousLocalPathInCloud.value ? '/' : (form.target_root.trim() || (isCloud.value ? '/' : ''))
  await loadPickerDir(startPath, true)
}

async function loadPickerDir(targetPath: string, fallbackToRoot = false) {
  const sourceKey = effectiveSourceKey.value
  if (!sourceKey) return
  pickerLoading.value = true
  try {
    const res = await browseStorageDir({
      source_key: sourceKey,
      path: targetPath,
      refresh: false,
      intent: 'dir_picker',
    })
    pickerPath.value = res.path
    pickerBreadcrumbs.value = res.breadcrumbs || []
    pickerDirs.value = (res.items || []).filter((e) => e.is_dir)
  } catch (err: any) {
    const httpStatus = Number(err?.response?.status || 0)
    const errCode = String(err?.response?.data?.code || '')
    const isNotFound = httpStatus === 404 || /NOT_FOUND|DIR_NOT_FOUND|PATH_NOT_FOUND/i.test(errCode)
    const rootFallback = isCloud.value ? '/' : ''
    if (isNotFound && fallbackToRoot && targetPath !== rootFallback) {
      try {
        const res = await browseStorageDir({
          source_key: sourceKey,
          path: rootFallback,
          refresh: false,
          intent: 'dir_picker',
        })
        pickerPath.value = res.path
        pickerBreadcrumbs.value = res.breadcrumbs || []
        pickerDirs.value = (res.items || []).filter((e) => e.is_dir)
        return
      } catch {
        // 交由下方错误提示处理
      }
    }
    setActionError(err, '读取目录失败')
  } finally {
    pickerLoading.value = false
  }
}

function confirmPickDir(pathVal?: string) {
  form.target_root = pathVal ?? pickerPath.value
  showDirPicker.value = false
  toast.success(`已选定目标目录：${form.target_root || '留空（原地整理）'}`)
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
    magic_regex_key: '',
    variety_mode: form.media_type === 'tv' ? form.variety_mode : 'global',
    variety_extra_policy: form.media_type === 'tv' ? form.variety_extra_policy : '',
    exclude_keywords: form.exclude_keywords_text.trim(),
    tmdb_season_skip_unmatched:
      form.media_type === 'tv' && form.variety_mode === 'tmdb_season'
        ? Boolean(form.tmdb_season_skip_unmatched)
        : false,
    classify_by_type: form.classify_by_type,
    classify_by_category: form.classify_by_category,
    min_file_size_mb: Math.max(0, Number(form.min_file_size_mb || 0)),
    sync_strm: form.sync_strm,
    scrape_nfo: form.scrape_nfo,
    save_as_identify_word: form.save_as_identify_word,
    async_mode: useAsync,
    items: props.context.items,
    item_overrides: Object.values(itemOverrides.value),
  }
}

async function handleTmdbSearch() {
  const q = tmdbQuery.value.trim()
  if (!q) return
  tmdbSearching.value = true
  try {
    actionError.value = null
    const res = await searchTMDB({ q, type: form.media_type })
    tmdbResults.value = (res.items || []).slice(0, 8)
  } catch (err) {
    setActionError(err, 'TMDB 搜索失败')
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
    actionError.value = null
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
    setActionError(err, 'AI 看图识片失败')
  } finally {
    visionLoading.value = false
  }
}

async function handlePreview() {
  const payload = buildPayload(false)
  if (!payload) return
  previewing.value = true
  applyResult.value = null
  actionError.value = null
  try {
    const res = await previewManualOrganize(payload)
    previewResult.value = res
    if (res.recommend_async) {
      form.async_mode = true
    }
  } catch (err) {
    setActionError(err, '生成整理预览失败')
  } finally {
    previewing.value = false
  }
}

async function handleApply() {
  const useAsync = shouldRunAsync.value
  const payload = buildPayload(useAsync)
  if (!payload) return
  applying.value = true
  actionError.value = null
  try {
    const res = await applyManualOrganize(payload)
    if (res.async && res.job) {
      toast.success('已转入后台异步整理，可在页面顶部实时查看进度或安全停止')
      emit('async-started', res.job)
      forceClose()
      return
    }
    applyResult.value = res
    initialFormSnapshot.value = serializeForm()
    toast.success(`手动整理完成：成功 ${res.succeeded} / 跳过 ${res.skipped} / 失败 ${res.failed}`)
    emit('applied', res)
  } catch (err) {
    setActionError(err, '执行整理失败')
  } finally {
    applying.value = false
  }
}

function forceClose() {
  dirtyConfirmOpen.value = false
  emit('update:open', false)
}

function close() {
  if (applying.value) return
  if (isDirty.value && !applyResult.value) {
    dirtyConfirmOpen.value = true
    return
  }
  forceClose()
}

function handleKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape' && props.open) {
    if (dirtyConfirmOpen.value) {
      dirtyConfirmOpen.value = false
      return
    }
    close()
  }
}

watch(
  () => props.open,
  (isOpen) => {
    if (typeof document === 'undefined') return
    document.body.style.overflow = isOpen ? 'hidden' : ''
  },
)

onMounted(() => {
  window.addEventListener('keydown', handleKeydown)
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', handleKeydown)
  if (typeof document !== 'undefined' && document.body.style.overflow === 'hidden') {
    document.body.style.overflow = ''
  }
})
</script>

<template>
  <Teleport to="body">
    <Transition name="organize-modal">
      <div
        v-if="open && activeCtx"
        role="dialog"
        aria-modal="true"
        aria-label="手动整理"
        class="organize-modal-backdrop fixed inset-0 z-[80] flex items-end justify-center p-2 sm:items-center sm:p-5"
        @click.self="close"
      >
        <div
          class="organize-glass-modal relative flex max-h-[91dvh] w-full max-w-[740px] flex-col overflow-hidden rounded-[24px] sm:max-h-[88dvh] sm:rounded-[28px]"
        >
          <!-- Header（局部渐变底 + 清晰高对比文字） -->
          <div class="organize-glass-header relative z-10 flex items-start justify-between gap-3 border-b border-[hsl(var(--border)/0.45)] px-4 py-3.5 sm:px-5 sm:py-4">
            <div class="min-w-0 flex-1">
              <div class="flex flex-wrap items-center gap-1.5 sm:gap-2">
                <span class="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-xl bg-[hsl(var(--primary)/0.14)] text-[hsl(var(--primary))] ring-1 ring-[hsl(var(--primary)/0.22)]">
                  <Wand2 class="h-3.5 w-3.5" />
                </span>
                <h3 class="text-[15px] font-semibold tracking-tight text-[hsl(var(--foreground))] sm:text-base">手动整理</h3>
                <span
                  class="inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] font-medium backdrop-blur-sm"
                  :class="
                    isCloud
                      ? 'border-sky-500/25 bg-sky-500/14 text-sky-700 dark:text-sky-300'
                      : 'border-emerald-500/25 bg-emerald-500/14 text-emerald-700 dark:text-emerald-300'
                  "
                >
                  <Cloud v-if="isCloud" class="h-3 w-3" />
                  <HardDrive v-else class="h-3 w-3" />
                  {{ isCloud ? `${activeCtx.storage_label || activeCtx.account_name || '云盘'} · 云端整理` : '本地 · 硬盘媒体整理' }}
                </span>
                <span class="rounded-full border border-[hsl(var(--border)/0.55)] bg-[hsl(var(--muted)/0.6)] px-2 py-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                  <template v-if="hasDirItems">含 {{ dirItemCount }} 个文件夹 · 自动展开</template>
                  <template v-else>共 {{ itemCount }} 项</template>
                </span>
              </div>
              <p class="mt-1 truncate text-[11.5px] text-[hsl(var(--muted-foreground))] sm:text-xs">
                {{ activeCtx.items[0]?.origin_path || activeCtx.items[0]?.path || activeCtx.items[0]?.name }}
                <template v-if="itemCount > 1"> 等 {{ itemCount }} 项</template>
              </p>
            </div>
            <button
              type="button"
              aria-label="关闭弹窗"
              class="shrink-0 rounded-full border border-[hsl(var(--border)/0.45)] bg-[hsl(var(--background)/0.45)] p-1.5 text-[hsl(var(--muted-foreground))] backdrop-blur-md transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] active:scale-95 cursor-pointer"
              @click="close"
            >
              <X class="h-4 w-4" />
            </button>
          </div>

          <!-- Body（通透滚动区） -->
          <div class="organize-glass-body relative z-10 flex-1 overflow-y-auto overscroll-contain px-4 py-3.5 space-y-3.5 sm:px-5 sm:py-4 sm:space-y-4">
            <!-- 操作错误与一键排障跳转 -->
            <div
              v-if="actionError"
              class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-rose-500/35 bg-rose-500/10 px-3 py-2 text-xs text-rose-700 dark:text-rose-300"
            >
              <span class="min-w-0 flex-1">{{ actionError.message }}</span>
              <div class="flex shrink-0 items-center gap-1.5">
                <Button
                  v-if="actionError.fixPath"
                  type="button"
                  size="sm"
                  variant="outline"
                  class="h-7 rounded-lg border-rose-500/40 bg-[hsl(var(--background)/0.85)] px-2.5 text-[11px] text-rose-700 hover:bg-rose-500/15 dark:text-rose-200"
                  @click="jumpToQuickFix(actionError.fixPath)"
                >
                  {{ actionError.fixLabel }} →
                </Button>
                <button
                  type="button"
                  class="rounded-md p-1 opacity-70 hover:opacity-100 cursor-pointer"
                  aria-label="关闭错误提示"
                  @click="actionError = null"
                >
                  <X class="h-3.5 w-3.5" />
                </button>
              </div>
            </div>

            <!-- 1. 整理方式 & 极简目的路径 -->
            <div class="grid gap-3 sm:grid-cols-3">
              <div>
                <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">整理方式</label>
                <select
                  v-model="form.action"
                  class="organize-glass-field h-9 w-full rounded-xl px-2.5 text-xs"
                >
                  <option v-for="opt in actionOptions" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
                </select>
              </div>
              <div class="sm:col-span-2">
                <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">
                  {{
                    isCloud
                      ? `目的路径（绑定「${currentCloudDisplayName}」云盘，留空原地整理）`
                      : '目的路径（已授权本地目录，留空原地整理）'
                  }}
                </label>
                <div class="flex gap-1.5">
                  <div class="relative min-w-0 flex-1">
                    <Input
                      v-model="form.target_root"
                      :placeholder="isCloud ? `留空原地整理，或点「选目录」选「${currentCloudDisplayName}」目录` : '留空原地整理，或点「选目录」选本地目录'"
                      class="organize-glass-field h-9 w-full rounded-xl text-xs"
                      :class="form.target_root ? 'pr-7' : ''"
                    />
                    <button
                      v-if="form.target_root"
                      type="button"
                      title="清空路径（改为原地整理）"
                      class="absolute right-2 top-1/2 -translate-y-1/2 rounded-full p-0.5 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                      @click="form.target_root = ''"
                    >
                      <X class="h-3.5 w-3.5" />
                    </button>
                  </div>
                  <Button
                    v-if="canPickDir"
                    type="button"
                    variant="outline"
                    size="sm"
                    class="organize-glass-btn h-9 shrink-0 rounded-xl px-3 text-xs"
                    :title="isCloud ? `浏览「${currentCloudDisplayName}」云盘目录树选择目标路径` : '浏览授权本地目录树选择目标路径'"
                    @click="openDirPicker"
                  >
                    <FolderTree class="mr-1 h-3.5 w-3.5" />
                    选目录
                  </Button>
                </div>
                <div
                  v-if="suspiciousLocalPathInCloud"
                  class="mt-1.5 flex items-start justify-between gap-2 rounded-xl border border-amber-500/40 bg-amber-500/12 px-2.5 py-1.5 text-[11px] text-amber-800 dark:text-amber-200 backdrop-blur-sm"
                >
                  <div class="flex items-start gap-1.5 min-w-0">
                    <AlertTriangle class="mt-0.5 h-3.5 w-3.5 shrink-0" />
                    <span>
                      检测到疑似本地/宿主机路径：当前仅在「{{ currentCloudDisplayName }}」云盘内移动，不会写入本地磁盘；若直接执行会在云盘内新建同名目录，建议改用「选目录」选择云盘真实路径。
                    </span>
                  </div>
                  <button
                    type="button"
                    class="shrink-0 rounded-lg border border-amber-500/40 px-1.5 py-0.5 font-medium hover:bg-amber-500/15 cursor-pointer"
                    @click="form.target_root = ''; openDirPicker()"
                  >
                    改选云盘目录
                  </button>
                </div>
              </div>
            </div>

            <!-- 内嵌可视化目录树选择器（自然展开/收起） -->
            <Transition name="organize-fold">
              <div
                v-if="showDirPicker"
                class="organize-glass-inset rounded-2xl border border-[hsl(var(--primary)/0.38)] p-3 space-y-2.5 text-xs"
              >
                <div class="flex flex-wrap items-center justify-between gap-2">
                  <div class="flex flex-wrap items-center gap-1 text-[11px]">
                    <FolderOpen class="h-3.5 w-3.5 text-amber-500" />
                    <template v-for="(crumb, idx) in pickerBreadcrumbs" :key="crumb.path">
                      <ChevronRight v-if="idx > 0" class="h-3 w-3 text-[hsl(var(--muted-foreground))]" />
                      <button
                        type="button"
                        class="rounded-md px-1.5 py-0.5 hover:bg-[hsl(var(--accent))] cursor-pointer"
                        :class="idx === pickerBreadcrumbs.length - 1 ? 'font-semibold text-[hsl(var(--foreground))]' : 'text-[hsl(var(--muted-foreground))]'"
                        @click="loadPickerDir(crumb.path)"
                      >
                        {{ crumb.name }}
                      </button>
                    </template>
                  </div>
                  <div class="flex items-center gap-1.5">
                    <Button type="button" size="sm" class="h-7 rounded-lg px-2.5 text-[11px]" @click="confirmPickDir()">
                      <Check class="mr-1 h-3 w-3" />
                      选中此目录
                    </Button>
                    <button
                      type="button"
                      class="rounded-lg p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] cursor-pointer"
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
                  class="rounded-xl border border-dashed border-[hsl(var(--border)/0.75)] py-4 text-center text-[11px] text-[hsl(var(--muted-foreground))]"
                >
                  当前目录下无子文件夹，可直接点击右上角「选中此目录」
                </div>
                <div
                  v-else
                  class="max-h-44 divide-y divide-[hsl(var(--border)/0.45)] overflow-y-auto rounded-xl border border-[hsl(var(--border)/0.65)] bg-[hsl(var(--background)/0.6)] dark:bg-black/30"
                >
                  <div
                    v-for="d in pickerDirs"
                    :key="d.path"
                    class="flex items-center justify-between gap-2 px-3 py-2 hover:bg-[hsl(var(--accent)/0.7)]"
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
                      class="shrink-0 rounded-lg border border-[hsl(var(--border)/0.75)] px-2 py-0.5 text-[10px] hover:bg-[hsl(var(--primary))] hover:text-[hsl(var(--primary-foreground))] cursor-pointer"
                      @click="confirmPickDir(d.path)"
                    >
                      选用
                    </button>
                  </div>
                </div>
              </div>
            </Transition>

            <!-- 2. 类型 / TMDB ID + 内嵌搜片 + AI 看图识片 -->
            <div class="grid gap-3 sm:grid-cols-3">
              <div>
                <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">媒体类型</label>
                <div class="organize-glass-inset grid grid-cols-2 gap-1 rounded-xl p-1">
                  <button
                    type="button"
                    class="rounded-lg py-1.5 text-xs font-medium transition cursor-pointer"
                    :class="form.media_type === 'tv' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
                    @click="form.media_type = 'tv'"
                  >
                    剧集 / 综艺
                  </button>
                  <button
                    type="button"
                    class="rounded-lg py-1.5 text-xs font-medium transition cursor-pointer"
                    :class="form.media_type === 'movie' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
                    @click="form.media_type = 'movie'"
                  >
                    电影
                  </button>
                </div>
              </div>
              <div class="sm:col-span-2">
                <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">TMDB ID（可选强锁定，留空自动识别）</label>
                <div class="flex gap-1.5">
                  <Input v-model="form.tmdb_id" type="number" placeholder="输入 TMDB ID 或点击搜片" class="organize-glass-field h-9 rounded-xl text-xs" />
                  <Button type="button" variant="outline" size="sm" class="organize-glass-btn h-9 shrink-0 rounded-xl" @click="showTmdbSearch = !showTmdbSearch">
                    <Search class="mr-1 h-3.5 w-3.5" />
                    搜片
                  </Button>
                  <Button
                    v-if="activeCtx.plan_item_id && itemCount === 1"
                    type="button"
                    variant="outline"
                    size="sm"
                    class="organize-glass-btn h-9 shrink-0 rounded-xl"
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

            <!-- 内嵌 TMDB 搜片小浮层（自然展开/收起） -->
            <Transition name="organize-fold">
              <div v-if="showTmdbSearch" class="organize-glass-inset rounded-2xl border border-[hsl(var(--primary)/0.38)] p-3 space-y-2.5">
                <div class="flex gap-2">
                  <Input
                    v-model="tmdbQuery"
                    placeholder="输入中文或英文片名搜 TMDB..."
                    class="organize-glass-field h-8 rounded-xl text-xs"
                    @keyup.enter="handleTmdbSearch"
                  />
                  <Button type="button" size="sm" class="h-8 shrink-0 rounded-xl" :disabled="tmdbSearching" @click="handleTmdbSearch">
                    <Loader2 v-if="tmdbSearching" class="mr-1 h-3.5 w-3.5 animate-spin" />
                    搜索
                  </Button>
                </div>
                <div v-if="tmdbResults.length" class="max-h-44 overflow-y-auto divide-y divide-[hsl(var(--border)/0.45)] rounded-xl border border-[hsl(var(--border)/0.65)] bg-[hsl(var(--background)/0.65)] dark:bg-black/30">
                  <button
                    v-for="m in tmdbResults"
                    :key="`${m.media_type}-${m.id}`"
                    type="button"
                    class="flex w-full items-center justify-between gap-2 px-3 py-2 text-left text-xs hover:bg-[hsl(var(--accent)/0.7)] cursor-pointer"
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
                    <span class="shrink-0 rounded-md bg-[hsl(var(--primary)/0.14)] px-1.5 py-0.5 font-mono text-[10px] text-[hsl(var(--primary))]">
                      #{{ m.id }}
                    </span>
                  </button>
                </div>
              </div>
            </Transition>

            <!-- 3. 本次命名模板 & 综艺编集策略 -->
            <div class="organize-glass-inset rounded-2xl p-3 space-y-3">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <span class="text-xs font-semibold text-[hsl(var(--foreground))]">本次命名模板与综艺编集策略</span>
                <span v-if="optionsData?.global_naming" class="max-w-full truncate text-[11px] text-[hsl(var(--muted-foreground))]">
                  全局默认：{{ form.media_type === 'movie' ? optionsData.global_naming.movie_file : optionsData.global_naming.tv_file }}
                </span>
              </div>

              <div class="grid gap-3 sm:grid-cols-2">
                <div>
                  <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">输出命名模板</label>
                  <select
                    :value="selectedNamingOption"
                    class="organize-glass-field h-9 w-full rounded-xl px-2.5 text-xs"
                    @change="handleNamingOptionChange"
                  >
                    <option value="global">跟随全局命名配置</option>
                    <option value="standard">标准简洁（片名.S01E01）</option>
                    <option value="multi_version">MP 自动多版本（保留 4K·HDR·杜比·帧率）</option>
                    <option v-for="tpl in customNamingTemplates" :key="tpl.id" :value="`tpl:${tpl.id}`">
                      ✨ 自定义模板：{{ tpl.name }}
                    </option>
                    <option value="custom">本次自定义模板</option>
                  </select>
                </div>

                <div v-if="form.media_type === 'tv'">
                  <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">综艺编集模式</label>
                  <select
                    v-model="form.variety_mode"
                    class="organize-glass-field h-9 w-full rounded-xl px-2.5 text-xs"
                  >
                    <option value="global">跟随全局 / 常规剧集命名</option>
                    <option value="date_seq">按发布时间顺序独立编集（推荐综艺上下集/加更）</option>
                    <option value="tmdb_season">TMDB 全季与特别篇精准归档（按播出日期+标题对齐 S00E131 / Season 00）</option>
                    <option value="slot">Emby 4 位槽位（同日多版本不撞集）</option>
                    <option value="keep_name">仅移目录、保留原文件名</option>
                  </select>
                </div>
              </div>

              <div v-if="form.naming_preset === 'custom'" class="grid gap-2.5 sm:grid-cols-2">
                <div>
                  <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">剧集文件名模板</label>
                  <Input
                    v-model="form.custom_tv_template"
                    placeholder="{title}.S{season}E{episode}.{media_tags}{ext}"
                    class="organize-glass-field h-9 rounded-xl font-mono text-xs"
                  />
                </div>
                <div>
                  <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">电影文件名模板</label>
                  <Input
                    v-model="form.custom_movie_template"
                    placeholder="{title_dot}.{year}.{media_tags}{ext}"
                    class="organize-glass-field h-9 rounded-xl font-mono text-xs"
                  />
                </div>
              </div>

              <div v-if="form.media_type === 'tv' && form.variety_mode !== 'global'" class="grid gap-2 sm:grid-cols-2">
                <div>
                  <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">加更 / 先导 / 彩蛋去向</label>
                  <select
                    v-model="form.variety_extra_policy"
                    class="organize-glass-field h-9 w-full rounded-xl px-2.5 text-xs"
                  >
                    <option value="">跟随全局默认</option>
                    <option value="same_season">与正片放同一季（顺序排列）</option>
                    <option value="season00">单独归入 Season 00 特别篇</option>
                    <option value="exclude">跳过衍生片段（不移动不改名）</option>
                  </select>
                </div>
                <div class="flex items-end text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                  <template v-if="form.variety_mode === 'tmdb_season'">
                    自动拉取 TMDB 全季分集（含 Season 0 特别篇），按播出日期与标题打分归入 Season 00 / Season XX 并使用 TMDB 绝对集号（如 S00E131）；低置信度自动标「待确认」防误改（请先锁定 TMDB ID）。
                  </template>
                  <template v-else>
                    按发布时间顺序编集会自动识别先导片、第 N 期上/下、加更、还有加更、超前彩蛋并去重排号。
                  </template>
                </div>
              </div>

              <!-- 排除关键词与 TMDB 全季未匹配跳过（v2.60.4） -->
              <div class="grid gap-2.5 sm:grid-cols-2">
                <div :class="form.media_type === 'tv' && form.variety_mode === 'tmdb_season' ? '' : 'sm:col-span-2'">
                  <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">排除关键词（跳过）</label>
                  <Input
                    v-model="form.exclude_keywords_text"
                    placeholder="逗号/换行分隔，示例：彩蛋, 预告, 花絮（命中自动标跳过）"
                    class="organize-glass-field h-9 rounded-xl text-xs"
                  />
                </div>
                <div
                  v-if="form.media_type === 'tv' && form.variety_mode === 'tmdb_season'"
                  class="flex flex-col justify-center rounded-xl border border-[hsl(var(--border)/0.6)] bg-[hsl(var(--background)/0.45)] px-3 py-2"
                >
                  <label class="flex items-center gap-2 text-xs font-medium text-[hsl(var(--foreground))] cursor-pointer">
                    <input
                      v-model="form.tmdb_season_skip_unmatched"
                      type="checkbox"
                      class="h-4 w-4 shrink-0 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]"
                    />
                    <span>TMDB 未匹配到剧集时跳过</span>
                  </label>
                  <p class="mt-0.5 pl-6 text-[10.5px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                    仅跳过 TMDB 0 候选文件，同日多集待确认正片与上游异常均保留保护。
                  </p>
                </div>
              </div>
            </div>

            <!-- 4. 片名 / 年份 / 最小文件大小（手机端 2 列自适应） -->
            <div class="grid grid-cols-2 gap-3 sm:grid-cols-4">
              <div class="col-span-2">
                <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">规范片名（留空自动识别）</label>
                <Input v-model="form.title" placeholder="如：现在就出发" class="organize-glass-field h-9 rounded-xl text-xs" />
              </div>
              <div>
                <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">年份</label>
                <Input v-model="form.year" type="number" placeholder="2026" class="organize-glass-field h-9 rounded-xl text-xs" />
              </div>
              <div>
                <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">最小文件 (MB)</label>
                <Input v-model="form.min_file_size_mb" type="number" min="0" placeholder="0 表示不限" class="organize-glass-field h-9 rounded-xl text-xs" />
              </div>
            </div>

            <div v-if="form.media_type === 'tv'" class="grid grid-cols-2 gap-3 sm:grid-cols-4">
              <div>
                <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">季号 (S)</label>
                <Input v-model="form.season" type="number" min="0" placeholder="自动识别" class="organize-glass-field h-9 rounded-xl text-xs" />
              </div>
              <div>
                <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">
                  {{ itemCount > 1 || hasDirItems ? '起始集号 (递增)' : '集号 (E)' }}
                </label>
                <Input v-model="form.episode" type="number" min="1" placeholder="自动识别" class="organize-glass-field h-9 rounded-xl text-xs" />
              </div>
              <div>
                <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">集号偏移</label>
                <Input v-model="form.episode_offset" placeholder="-12 或 EP*2" class="organize-glass-field h-9 rounded-xl text-xs font-mono" />
              </div>
              <div>
                <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">指定 Part / 版本</label>
                <div class="flex gap-1">
                  <Input v-model="form.part" placeholder="上/下" class="organize-glass-field h-9 rounded-xl text-xs" />
                  <Input v-model="form.version_tag" placeholder="加更版" class="organize-glass-field h-9 rounded-xl text-xs" />
                </div>
              </div>
            </div>

            <!-- 5. 分类与联动开关 -->
            <div class="organize-glass-inset rounded-2xl p-3 space-y-2.5 text-xs">
              <div class="grid gap-2 sm:grid-cols-2">
                <label
                  class="flex items-center gap-2 cursor-pointer"
                  title="在目的路径下自动补一层「电影」或「电视剧」目录（如 /媒体库/电视剧/作品名）；若目的路径已选到具体分类或作品目录可不勾选"
                >
                  <input v-model="form.classify_by_type" type="checkbox" class="h-3.5 w-3.5 accent-[hsl(var(--primary))]" />
                  <span>
                    按类型分类
                    <span class="text-[hsl(var(--muted-foreground))]">（自动加「电影 / 电视剧」目录，选总根目录时勾）</span>
                  </span>
                </label>
                <label
                  class="flex items-center gap-2 cursor-pointer"
                  title="套用「设置 → 分类规则」自动归入国产剧、欧美剧、综艺、日番、华语电影等子目录；若目的路径末尾已包含该目录名，系统会自动去重，不会套娃生成 /综艺/综艺"
                >
                  <input v-model="form.classify_by_category" type="checkbox" class="h-3.5 w-3.5 accent-[hsl(var(--primary))]" />
                  <span>
                    按类别分类
                    <span class="text-[hsl(var(--muted-foreground))]">（按分类规则归入国产剧/综艺/日番等，不重复建同名目录）</span>
                  </span>
                </label>
                <label v-if="isCloud" class="flex items-center gap-2 cursor-pointer">
                  <input v-model="form.sync_strm" type="checkbox" class="h-3.5 w-3.5 accent-[hsl(var(--primary))]" />
                  <span>云端整理后同步刷新缓存与 STRM</span>
                </label>
                <label v-else class="flex items-center gap-2 cursor-pointer">
                  <input v-model="form.scrape_nfo" type="checkbox" class="h-3.5 w-3.5 accent-[hsl(var(--primary))]" />
                  <span>整理完成后自动刮削本地 NFO / 海报</span>
                </label>
                <label
                  class="flex items-center gap-2 cursor-pointer"
                  title="少量单文件不勾即可秒出结果；整目录、大文件或大批量整理建议勾选，提交后可关闭弹窗并随时在顶栏查看进度或安全停止"
                >
                  <input v-model="form.async_mode" type="checkbox" class="h-3.5 w-3.5 accent-[hsl(var(--primary))]" />
                  <span>
                    后台异步执行
                    <span class="text-[hsl(var(--muted-foreground))]">（建议大文件/整目录勾选，顶栏进度条 + 可安全停止）</span>
                  </span>
                </label>
              </div>

              <div class="grid gap-2.5 sm:grid-cols-2 items-end border-t border-[hsl(var(--border)/0.45)] pt-2.5">
                <div
                  class="space-y-1"
                  title="填写后优先归入该分类子目录（若目的路径已包含同名目录会自动去重不套娃）；清空留空则按上方「按类别分类」开关决定"
                >
                  <label class="block text-[11px] font-medium text-[hsl(var(--foreground)/0.88)]">
                    指定分类子目录
                    <span class="font-normal text-[hsl(var(--muted-foreground))]">（可选，留空按上方规则）</span>
                  </label>
                  <div class="relative">
                    <Input
                      v-model="form.category"
                      placeholder="例如：综艺 / 国产剧 / 日番（留空自动）"
                      class="organize-glass-field h-8 rounded-xl pr-7 text-xs"
                    />
                    <button
                      v-if="form.category"
                      type="button"
                      class="absolute right-2 top-1/2 -translate-y-1/2 rounded-full p-0.5 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                      title="清空分类子目录"
                      @click="form.category = ''"
                    >
                      <X class="h-3 w-3" />
                    </button>
                  </div>
                </div>
                <label class="flex items-center gap-2 sm:pb-1.5 cursor-pointer">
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
            <Transition name="organize-fold">
              <div v-if="previewResult" class="organize-glass-inset rounded-2xl overflow-hidden">
                <div class="flex flex-wrap items-center justify-between gap-2 border-b border-[hsl(var(--border)/0.5)] bg-[hsl(var(--muted)/0.38)] px-3.5 py-2 text-xs">
                  <div class="flex flex-wrap items-center gap-2">
                    <span class="font-semibold">整理预览计划（{{ previewResult.total }} 个视频）</span>
                    <span v-if="previewResult.expanded_dir_count" class="rounded bg-sky-500/15 px-1.5 py-0.5 text-[10px] text-sky-700 dark:text-sky-300">
                      已展开 {{ previewResult.expanded_dir_count }} 个目录
                    </span>
                    <span v-if="previewResult.filtered_small_count" class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
                      过滤小文件 {{ previewResult.filtered_small_count }}
                    </span>
                    <span v-if="previewResult.excluded_count" class="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] text-amber-700 dark:text-amber-300">
                      跳过衍生 {{ previewResult.excluded_count }}
                    </span>
                    <span v-if="previewResult.needs_confirm_count" class="rounded bg-amber-500/20 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 dark:text-amber-300">
                      待确认 {{ previewResult.needs_confirm_count }}（未确认项执行时跳过）
                    </span>
                    <button
                      v-if="adoptableConfirmRows.length > 0"
                      type="button"
                      class="rounded-full border border-emerald-500/35 bg-emerald-500/15 px-2 py-0.5 text-[10px] font-medium text-emerald-700 hover:bg-emerald-500/25 dark:text-emerald-300 cursor-pointer disabled:opacity-50"
                      :disabled="previewing"
                      @click="confirmAllCandidates"
                    >
                      ✓ 一键采纳全部候选 ({{ adoptableConfirmRows.length }})
                    </button>
                    <button
                      v-if="confirmedOverrideCount > 0"
                      type="button"
                      class="rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--background)/0.7)] px-2 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer disabled:opacity-50"
                      :disabled="previewing"
                      @click="clearAllConfirmOverrides"
                    >
                      撤销已采纳 ({{ confirmedOverrideCount }})
                    </button>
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
                <div class="max-h-64 divide-y divide-[hsl(var(--border)/0.45)] overflow-y-auto text-xs">
                  <div
                    v-for="(row, i) in previewResult.items"
                    :key="i"
                    class="px-3.5 py-2 space-y-0.5"
                    :class="row.conflict || row.needs_confirm ? 'bg-amber-500/10' : row.excluded ? 'opacity-60' : ''"
                  >
                    <div class="truncate text-[11px] text-[hsl(var(--muted-foreground))]">原：{{ row.origin_path || row.origin_name }}</div>
                    <div class="flex items-center justify-between gap-2">
                      <span class="truncate font-medium text-[hsl(var(--foreground))]">
                        {{
                          row.excluded
                            ? '跳过：' + (row.excluded_reason || '按策略排除')
                            : row.needs_confirm
                              ? '待确认（保护不移动）：' + row.origin_name
                              : '新：' + row.target_path
                        }}
                      </span>
                      <div class="flex shrink-0 items-center gap-1">
                        <span
                          v-if="row.confirmed_by_user"
                          class="rounded bg-emerald-500/20 px-1.5 py-0.5 text-[10px] font-medium text-emerald-700 dark:text-emerald-300"
                        >
                          已确认
                        </span>
                        <button
                          v-if="row.confirmed_by_user"
                          type="button"
                          class="rounded border border-[hsl(var(--border))] px-1.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                          :disabled="previewing"
                          @click="revokeRowOverride(row.origin_path)"
                        >
                          撤销
                        </button>
                        <button
                          v-if="row.needs_confirm && row.candidate_season != null && row.candidate_episode != null"
                          type="button"
                          class="rounded border border-emerald-500/40 bg-emerald-500/15 px-1.5 py-0.5 font-mono text-[10px] font-medium text-emerald-700 hover:bg-emerald-500/25 dark:text-emerald-300 cursor-pointer"
                          :disabled="previewing"
                          @click="confirmCandidateRow(row)"
                        >
                          ✓ 采纳 {{ formatSeBadge(row.candidate_season, row.candidate_episode) }}
                        </button>
                        <button
                          v-if="row.needs_confirm"
                          type="button"
                          class="rounded border border-[hsl(var(--border))] bg-[hsl(var(--background)/0.75)] px-1.5 py-0.5 text-[10px] text-[hsl(var(--foreground)/0.85)] hover:bg-[hsl(var(--muted))] cursor-pointer"
                          :disabled="previewing"
                          @click="openInlineOverride(row)"
                        >
                          改季集
                        </button>
                        <span
                          v-if="typeof row.confidence === 'number'"
                          class="rounded px-1.5 py-0.5 font-mono text-[10px]"
                          :class="row.confidence >= 0.8 && !row.needs_confirm ? 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-300' : 'bg-amber-500/20 text-amber-700 dark:text-amber-300'"
                        >
                          {{ Math.round(row.confidence * 100) }}%
                        </span>
                        <span
                          v-if="!row.excluded && !row.needs_confirm && row.orig_episode && row.episode && row.orig_episode !== row.episode"
                          class="rounded bg-sky-500/15 px-1.5 py-0.5 font-mono text-[10px] text-sky-600 dark:text-sky-300"
                        >
                          E{{ String(row.orig_episode).padStart(2, '0') }} → E{{ String(row.episode).padStart(2, '0') }}
                        </span>
                      </div>
                    </div>
                    <div
                      v-if="row.needs_confirm && row.candidate_target_path"
                      class="truncate text-[11px] text-emerald-700/90 dark:text-emerald-300/90"
                    >
                      候选目标：{{ row.candidate_target_path }}
                    </div>
                    <div
                      v-if="editingOverridePath === row.origin_path"
                      class="mt-1 flex flex-wrap items-center gap-1.5 rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--background)/0.8)] px-2 py-1.5"
                    >
                      <span class="text-[10px] text-[hsl(var(--muted-foreground))]">指定季/集：</span>
                      <label class="inline-flex items-center gap-1 text-[10px]">
                        <span>S</span>
                        <input
                          v-model="editOverrideSeason"
                          type="number"
                          min="0"
                          max="99"
                          class="h-6 w-12 rounded border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-1.5 text-[11px] font-mono"
                        />
                      </label>
                      <label class="inline-flex items-center gap-1 text-[10px]">
                        <span>E</span>
                        <input
                          v-model="editOverrideEpisode"
                          type="number"
                          min="1"
                          max="9999"
                          class="h-6 w-14 rounded border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-1.5 text-[11px] font-mono"
                        />
                      </label>
                      <button
                        type="button"
                        class="rounded bg-[hsl(var(--primary))] px-2 py-0.5 text-[10px] font-medium text-[hsl(var(--primary-foreground))] cursor-pointer"
                        :disabled="previewing"
                        @click="submitInlineOverride(row)"
                      >
                        确认
                      </button>
                      <button
                        type="button"
                        class="rounded border border-[hsl(var(--border))] px-1.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))] cursor-pointer"
                        @click="editingOverridePath = null"
                      >
                        取消
                      </button>
                    </div>
                    <div v-if="row.match_reason" class="text-[11px] text-[hsl(var(--muted-foreground))]">{{ row.match_reason }}</div>
                    <div v-if="row.conflict" class="text-[11px] text-amber-600 dark:text-amber-400">⚠ {{ row.conflict_reason }}</div>
                  </div>
                </div>
              </div>
            </Transition>

            <!-- 7. 同步执行结果 -->
            <Transition name="organize-fold">
              <div v-if="applyResult" class="rounded-2xl border border-emerald-500/35 bg-emerald-500/12 p-3 text-xs space-y-1.5 backdrop-blur-sm">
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
            </Transition>
          </div>

          <!-- Footer（局部渐变托底 + 手机安全区适配） -->
          <div class="organize-glass-footer relative z-10 flex flex-wrap items-center justify-between gap-2 border-t border-[hsl(var(--border)/0.45)] px-4 pt-3 pb-[max(0.85rem,env(safe-area-inset-bottom))] sm:px-5 sm:py-3.5">
            <Button type="button" variant="outline" size="sm" class="organize-glass-btn rounded-xl" @click="close">关闭</Button>
            <div class="flex flex-1 justify-end items-center gap-2 sm:flex-initial">
              <Button type="button" variant="outline" size="sm" class="organize-glass-btn rounded-xl" :disabled="previewing || applying" @click="handlePreview">
                <Loader2 v-if="previewing" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
                <Eye v-else class="mr-1.5 h-3.5 w-3.5" />
                预览
              </Button>
              <Button type="button" size="sm" class="rounded-xl shadow-md" :disabled="applying || previewing" @click="handleApply">
                <Loader2 v-if="applying" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
                <Play v-else class="mr-1.5 h-3.5 w-3.5" />
                {{ shouldRunAsync ? '后台异步整理' : '执行整理' }}
              </Button>
            </div>
          </div>
        </div>
      </div>
    </Transition>

    <!-- 表单脏态防误关确认弹窗 -->
    <div
      v-if="dirtyConfirmOpen"
      role="alertdialog"
      aria-modal="true"
      class="fixed inset-0 z-[95] flex items-center justify-center modal-backdrop p-4 "
      @click.self="dirtyConfirmOpen = false"
    >
      <div class="modal-surface w-full max-w-sm rounded-[24px] p-5 shadow-2xl sm:rounded-[28px]">
        <h4 class="text-sm font-semibold text-[hsl(var(--foreground))]">放弃未执行的整理设置？</h4>
        <p class="mt-2 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
          当前手动整理表单已有改动，关闭弹窗将丢失已填写的片名、目标路径或命名配置。
        </p>
        <div class="mt-4 flex items-center justify-end gap-2">
          <Button type="button" variant="outline" size="sm" @click="dirtyConfirmOpen = false">继续编辑</Button>
          <Button type="button" size="sm" class="bg-rose-600 text-white hover:bg-rose-700" @click="forceClose">放弃并关闭</Button>
        </div>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
/* 方案 A · 清透雪白悬浮：零模糊 + 极轻冷灰遮罩，背后文件列表清晰可见 */
.organize-modal-backdrop {
  background: rgba(15, 23, 42, 0.14);
}

/* 浅色主题：纯净冷白高明度悬浮卡片 + 细腻层次投影（告别灰黄浑浊） */
.organize-glass-modal {
  background: rgba(255, 255, 255, 0.96);
  backdrop-filter: blur(16px);
  -webkit-backdrop-filter: blur(16px);
  border: 1px solid rgba(15, 23, 42, 0.1);
  box-shadow:
    inset 0 1px 0 rgba(255, 255, 255, 0.95),
    0 24px 60px -12px rgba(15, 23, 42, 0.22),
    0 4px 16px -4px rgba(15, 23, 42, 0.08);
}

/* 顶部细腻高光线 */
.organize-glass-modal::before {
  content: "";
  position: absolute;
  inset: 0 0 auto 0;
  height: 1px;
  pointer-events: none;
  z-index: 20;
  background: linear-gradient(
    90deg,
    transparent 8%,
    rgba(255, 255, 255, 0.92) 50%,
    transparent 92%
  );
}

.organize-glass-header {
  background: rgba(255, 255, 255, 0.98);
}

.organize-glass-footer {
  background: #f8fafc;
}

.organize-glass-inset {
  border: 1px solid rgba(15, 23, 42, 0.08);
  background: #f8fafc;
}

.organize-glass-field {
  border: 1px solid #cbd5e1;
  background: #ffffff;
  color: hsl(var(--foreground));
  transition: border-color 0.18s ease, background-color 0.18s ease, box-shadow 0.18s ease;
}

.organize-glass-field:focus {
  outline: none;
  border-color: hsl(var(--primary) / 0.75);
  background: #ffffff;
  box-shadow: 0 0 0 2px hsl(var(--primary) / 0.14);
}

.organize-glass-btn {
  background: #ffffff;
  border-color: #cbd5e1;
}

/* 自然展开 / 收起特效（桌面端居中弹性缩放 + 手机端丝滑上浮回落） */
.organize-modal-enter-active {
  transition: opacity 0.26s ease-out;
}
.organize-modal-leave-active {
  transition: opacity 0.22s ease-in;
}
.organize-modal-enter-from,
.organize-modal-leave-to {
  opacity: 0;
}

.organize-modal-enter-active .organize-glass-modal {
  transition:
    transform 0.34s cubic-bezier(0.22, 1, 0.36, 1),
    opacity 0.26s ease-out,
    filter 0.28s ease-out;
}
.organize-modal-leave-active .organize-glass-modal {
  transition:
    transform 0.22s cubic-bezier(0.4, 0, 1, 1),
    opacity 0.2s ease-in,
    filter 0.2s ease-in;
}

.organize-modal-enter-from .organize-glass-modal {
  opacity: 0;
  transform: translateY(16px) scale(0.955);
  filter: blur(4px);
}
.organize-modal-leave-to .organize-glass-modal {
  opacity: 0;
  transform: translateY(12px) scale(0.965);
  filter: blur(3px);
}

@media (max-width: 639px) {
  .organize-modal-enter-from .organize-glass-modal {
    opacity: 0;
    transform: translateY(34px) scale(0.985);
    filter: blur(2px);
  }
  .organize-modal-leave-to .organize-glass-modal {
    opacity: 0;
    transform: translateY(28px) scale(0.985);
    filter: blur(2px);
  }
}

/* 子区块（目录树 / TMDB 搜片 / 预览结果）自然展开收起过渡 */
.organize-fold-enter-active {
  transition:
    opacity 0.24s cubic-bezier(0.22, 1, 0.36, 1),
    transform 0.26s cubic-bezier(0.22, 1, 0.36, 1);
}
.organize-fold-leave-active {
  transition:
    opacity 0.16s ease-in,
    transform 0.18s ease-in;
}
.organize-fold-enter-from,
.organize-fold-leave-to {
  opacity: 0;
  transform: translateY(-6px) scale(0.985);
}
</style>

<style>
/* 非 scoped 暗色覆盖：避免 Vue scoped + Tailwind v4 将 :global(.dark) 裁成裸 .dark */
html.dark .organize-modal-backdrop {
  background: rgba(0, 0, 0, 0.36);
}

html.dark .organize-glass-modal {
  background: rgba(20, 23, 30, 0.96);
  backdrop-filter: blur(18px);
  -webkit-backdrop-filter: blur(18px);
  border-color: rgba(255, 255, 255, 0.12);
  box-shadow:
    inset 0 1px 0 rgba(255, 255, 255, 0.14),
    0 28px 68px -12px rgba(0, 0, 0, 0.72),
    0 0 0 1px rgba(255, 255, 255, 0.05);
}

html.dark .organize-glass-modal::before {
  background: linear-gradient(
    90deg,
    transparent 8%,
    rgba(255, 255, 255, 0.28) 50%,
    transparent 92%
  );
}

html.dark .organize-glass-header {
  background: rgba(24, 28, 36, 0.96);
}

html.dark .organize-glass-footer {
  background: rgba(16, 19, 25, 0.96);
}

html.dark .organize-glass-inset {
  border-color: rgba(255, 255, 255, 0.09);
  background: rgba(255, 255, 255, 0.04);
}

html.dark .organize-glass-field {
  border-color: rgba(255, 255, 255, 0.14);
  background: rgba(12, 14, 19, 0.85);
  color: hsl(var(--foreground));
}

html.dark .organize-glass-field:focus {
  border-color: hsl(var(--primary) / 0.75);
  background: rgba(15, 18, 25, 0.96);
}

html.dark .organize-glass-btn {
  background: rgba(255, 255, 255, 0.07);
  border-color: rgba(255, 255, 255, 0.14);
}
</style>
