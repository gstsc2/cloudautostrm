<script setup lang="ts">
import BaseModal from '@/components/ui/BaseModal.vue'
import { ref, reactive, computed, watch } from 'vue'
import { useRouter } from 'vue-router'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { Input } from '@/components/ui/input'
import { Search, Loader2, X, History, Trash2, CheckCircle2, XCircle, HelpCircle, Eye, Square, CheckSquare, RefreshCw } from 'lucide-vue-next'
import { previewShare } from '@/api/tasks'
import { useSearchRequest, isSearchCanceled } from '@/lib/searchRequest'
import { useAuthStore } from '@/stores/auth'
import { TASK_WRITE } from '@/constants/permissions'
import { enableBuiltinSources, fetchTaskSuggestions, verifyTaskSuggestions } from '@/api/resourceSearch'
import { fetchResourceSearchHealth, type ResourceSearchHealthResult } from '@/api/opsCenter'
import { RESOURCE_SEARCH_SOURCE_LABELS, type TaskSuggestionItem } from '@/types/resourceSearch'
import { detectDriveTypeByUrl, getDriveTypeLabel } from '@/utils/driveType'
import DriveIcon from '@/components/business/drive/DriveIcon.vue'
import SharePreviewDialog, { type SharePreviewAction, type SharePreviewContext } from '@/components/business/drama/SharePreviewDialog.vue'

function safeExternalShareUrl(raw?: string | null): string | undefined {
  const s = String(raw || '').trim()
  if (!s) return undefined
  if (/^(https?:\/\/|magnet:)/i.test(s)) return s
  return undefined
}

/** 多选模式下的底部动作按钮定义 */
export interface ResourceSearchAction {
  key: string
  label: string
  /** 最少选中数（默认 1） */
  min?: number
  /** 最多选中数（不传不限） */
  max?: number
}

interface Props {
  visible: boolean
  initialQuery?: string
  /** 已确定的网盘类型（指定账号，或自动+已填分享链接推断），传入后只搜该网盘资源 */
  driveType?: string | null
  /** 待选网盘类型集合（已有账号类型），driveType 为空时用于限定搜索范围 */
  driveTypes?: string[] | null
  /** 多选模式：行勾选 + 底部 actions 按钮；默认 false 保持单选点选即回填 */
  multiSelect?: boolean
  /** 多选模式底部动作按钮 */
  actions?: ResourceSearchAction[] | null
  /** 逐条只读预览的重命名上下文（pattern/replace 等） */
  previewContext?: SharePreviewContext | null
  /** 可选 TMDB 上下文：用于聚影本地提权、RE0 精准透传与季感知打分 */
  tmdbId?: number | null
  mediaType?: string | null
  season?: number | null
}

const props = withDefaults(defineProps<Props>(), {
  initialQuery: '',
  driveType: null,
  driveTypes: null,
  multiSelect: false,
  actions: null,
  previewContext: null,
  tmdbId: null,
  mediaType: null,
  season: null,
})

const emit = defineEmits<{
  'update:visible': [val: boolean]
  select: [item: TaskSuggestionItem]
  action: [key: string, items: TaskSuggestionItem[]]
}>()

const router = useRouter()

// ===== State =====
const HISTORY_KEY = 'resource_search_history'
const PAGE_SIZE = 30
const PREVERIFY_TOP_N = 8

const query = ref('')
const inputRef = ref<InstanceType<typeof Input> | null>(null)
const listRef = ref<HTMLDivElement | null>(null)

const search = reactive({
  loading: false,
  verifying: false,
  deep: 0 as 0 | 1,
  message: '',
  items: [] as TaskSuggestionItem[],
  searched: false,
})

const selectedSource = ref<string>('all')
const selectedDrive = ref<string>('all')
const visibleCount = ref(PAGE_SIZE)
const history = ref<string[]>(loadHistory())
const sourceHealth = ref<ResourceSearchHealthResult | null>(null)
const probingHealth = ref(false)

const auth = useAuthStore()
const enabling = ref(false)
const healthRequest = useSearchRequest(() => { probingHealth.value = false })
const enableRequest = useSearchRequest(() => { enabling.value = false })
const searchRequest = useSearchRequest(() => {
  search.loading = false
  search.verifying = false
})
let activeSearch: ReturnType<typeof searchRequest.start> | undefined

function cancelAll() {
  searchRequest.cancel()
  healthRequest.cancel()
  enableRequest.cancel()
}

async function loadSourceHealth(force = false) {
  if (!props.visible) return
  const req = healthRequest.start()
  probingHealth.value = true
  try {
    const result = await fetchResourceSearchHealth(force, req.signal)
    if (req.current() && props.visible) sourceHealth.value = result
  } catch (err) {
    if (!req.ignore(err) && props.visible && !force) sourceHealth.value = null
  } finally {
    if (req.current()) probingHealth.value = false
  }
}

async function enableSources() {
  const req = enableRequest.start()
  searchRequest.cancel()
  healthRequest.cancel()
  enabling.value = true
  try {
    await enableBuiltinSources(req.signal)
    if (!req.current() || !props.visible) return
    void loadSourceHealth(true)
    await doSearch(search.deep, false, true)
  } catch (err) {
    if (!req.ignore(err) && props.visible) search.message = '未能启用全部搜索源，请检查搜索源设置'
  } finally {
    if (req.current()) enabling.value = false
  }
}

// 多选状态（按 shareurl 去重）
const selectedUrls = ref(new Map<string, string>())
const selectedItems = computed(() =>
  search.items.filter(x => x.shareurl && selectedUrls.value.has(x.shareurl)).map(item => {
    const target = selectedUrls.value.get(item.shareurl)
    return target ? { ...item, shareurl: target, directorySelected: true } : item
  }),
)

function isSelected(item: TaskSuggestionItem): boolean {
  return Boolean(item.shareurl && selectedUrls.value.has(item.shareurl))
}

function toggleSelect(item: TaskSuggestionItem, target = '') {
  if (!item.shareurl || item.verify === false) return
  const next = new Map(selectedUrls.value)
  if (next.has(item.shareurl)) next.delete(item.shareurl)
  else next.set(item.shareurl, target)
  selectedUrls.value = next
}

function actionDisabled(action: ResourceSearchAction): boolean {
  const n = selectedItems.value.length
  if (n < Math.max(1, action.min ?? 1)) return true
  if (action.max != null && n > action.max) return true
  return false
}

function runAction(action: ResourceSearchAction) {
  if (actionDisabled(action)) return
  emit('action', action.key, selectedItems.value.slice())
  close()
}

// 逐条预览（支持在预览详情页直接替换主链接 / 添加到备用链接，不必退回列表再找）
const previewVisible = ref(false)
const previewUrl = ref('')
const previewItem = ref<TaskSuggestionItem | null>(null)
const lastPreviewedUrl = ref('')
const addedBackupUrls = ref<Set<string>>(new Set())

const previewShareActions = computed<SharePreviewAction[]>(() => {
  const item = previewItem.value
  if (!item || item.verify === false) return []
  if (props.multiSelect && props.actions && props.actions.length) {
    return props.actions.map((act) => ({
      key: act.key,
      label: act.key === 'append_backup' ? '添加到备用链接' : act.label,
      variant: act.key === 'append_backup' ? 'outline' : 'default',
    }))
  }
  return [{ key: '__select__', label: '选用此链接', variant: 'default' }]
})

function openItemPreview(item: TaskSuggestionItem) {
  if (!item.shareurl) return
  previewItem.value = item
  previewUrl.value = item.shareurl
  lastPreviewedUrl.value = item.shareurl
  previewVisible.value = true
}

function handlePreviewShareAction(payload: { key: string; shareurl: string }) {
  const item = previewItem.value
  if (!item) return
  const effectiveItem: TaskSuggestionItem = { ...item, shareurl: payload.shareurl, directorySelected: true }

  if (payload.key === '__select__') {
    previewVisible.value = false
    emit('select', effectiveItem)
    close()
    return
  }
  if (payload.key === 'append_backup') {
    emit('action', 'append_backup', [effectiveItem])
    const next = new Set(addedBackupUrls.value)
    next.add(item.shareurl)
    addedBackupUrls.value = next
    // 添加到备用链接后仅关闭详情，保留搜索列表方便继续查看并追加更多备用源
    previewVisible.value = false
    return
  }
  previewVisible.value = false
  emit('action', payload.key, [effectiveItem])
  close()
}

function handlePreviewToggleSelect(target: string) {
  if (!previewItem.value) return
  toggleSelect(previewItem.value, target)
}

// 按分享链接缓存网盘类型，避免 computed 中重复正则探测
const driveTypeCache = new Map<string, string>()
function itemDriveType(item: TaskSuggestionItem): string {
  const url = String(item.shareurl || '')
  if (!url) return 'unknown'
  let dt = driveTypeCache.get(url)
  if (dt === undefined) {
    dt = String(detectDriveTypeByUrl(url) || 'unknown')
    driveTypeCache.set(url, dt)
  }
  return dt
}

// ===== History =====
function loadHistory(): string[] {
  try {
    const raw = localStorage.getItem(HISTORY_KEY)
    const arr = JSON.parse(raw || '[]')
    return Array.isArray(arr) ? arr.filter((x) => typeof x === 'string' && x.trim()).slice(0, 10) : []
  } catch {
    return []
  }
}

function pushHistory(q: string) {
  const v = q.trim()
  if (!v) return
  const next = [v, ...history.value.filter((x) => x !== v)].slice(0, 10)
  history.value = next
  try {
    localStorage.setItem(HISTORY_KEY, JSON.stringify(next))
  } catch { /* ignore */ }
}

function clearHistory() {
  history.value = []
  try {
    localStorage.removeItem(HISTORY_KEY)
  } catch { /* ignore */ }
}

// ===== Derived =====
const SOURCE_KEY_BY_LABEL = new Map<string, string>(
  Object.entries(RESOURCE_SEARCH_SOURCE_LABELS).map(([k, v]) => [v.trim().toLowerCase(), k]),
)

function resolveSourceKey(raw: string): string {
  const t = raw.trim()
  if (!t) return 'unknown'
  const lower = t.toLowerCase()
  if (RESOURCE_SEARCH_SOURCE_LABELS[t]) return t
  if (RESOURCE_SEARCH_SOURCE_LABELS[lower]) return lower
  return SOURCE_KEY_BY_LABEL.get(lower) || t
}

function itemSources(item: TaskSuggestionItem): Array<{ key: string; label: string }> {
  const out: Array<{ key: string; label: string }> = []
  const seen = new Set<string>()
  const push = (rawKey?: string | null, rawLabel?: string | null) => {
    const base = String(rawKey || '').trim() || String(rawLabel || '').trim()
    if (!base) return
    const key = resolveSourceKey(base)
    if (seen.has(key)) return
    seen.add(key)
    const label = RESOURCE_SEARCH_SOURCE_LABELS[key] || String(rawLabel || '').trim() || String(rawKey || '').trim() || key
    out.push({ key, label })
  }
  push(item.source_key, item.source)
  if (Array.isArray(item.merged_sources)) {
    for (const s of item.merged_sources) push(s, s)
  }
  if (!out.length) out.push({ key: 'unknown', label: 'unknown' })
  return out
}

function itemDisplaySources(item: TaskSuggestionItem): Array<{ key: string; label: string }> {
  const list = itemSources(item)
  if (list.length === 1 && list[0].key === 'unknown' && !item.source && !(item.merged_sources && item.merged_sources.length)) {
    return []
  }
  return list
}

// 渠道/网盘两个维度叠加筛选；各自的计数基于另一维度筛选后的结果
function matchSource(item: TaskSuggestionItem) {
  if (selectedSource.value === 'all') return true
  return itemSources(item).some((s) => s.key === selectedSource.value)
}

function matchDrive(item: TaskSuggestionItem) {
  if (selectedDrive.value === 'all') return true
  return itemDriveType(item) === selectedDrive.value
}

const sourceOptions = computed(() => {
  const map = new Map<string, { key: string; label: string; count: number }>()
  for (const item of search.items) {
    if (!matchDrive(item)) continue
    for (const src of itemSources(item)) {
      const entry = map.get(src.key) || { key: src.key, label: src.label, count: 0 }
      entry.count += 1
      map.set(src.key, entry)
    }
  }
  return [...map.values()]
})

const driveOptions = computed(() => {
  const map = new Map<string, { key: string; label: string; count: number }>()
  for (const item of search.items) {
    if (!matchSource(item)) continue
    const key = itemDriveType(item)
    const entry = map.get(key) || { key, label: getDriveTypeLabel(key), count: 0 }
    entry.count += 1
    map.set(key, entry)
  }
  return [...map.values()].sort((a, b) => b.count - a.count)
})

const filteredItems = computed(() => search.items.filter((x) => matchSource(x) && matchDrive(x)))

const sourceAllCount = computed(() => search.items.filter(matchDrive).length)
const driveAllCount = computed(() => search.items.filter(matchSource).length)

const displayItems = computed(() => filteredItems.value.slice(0, visibleCount.value))

// 搜索范围提示：优先展示已确定的单一网盘类型，否则展示已有账号类型集合
const scopeHint = computed(() => {
  const dt = String(props.driveType || '').trim()
  if (dt) return `已限定 ${getDriveTypeLabel(dt)}`
  const list = (props.driveTypes || []).map((x) => String(x || '').trim()).filter(Boolean)
  if (list.length) return `已有账号：${list.map((x) => getDriveTypeLabel(x)).join(' / ')}`
  return ''
})

const stats = computed(() => {
  const list = filteredItems.value
  return {
    total: list.length,
    valid: list.filter((x) => x.verify === true).length,
    invalid: list.filter((x) => x.verify === false).length,
    verifying: list.filter((x) => x.verifyStatus === 'verifying').length,
    unverified: list.filter((x) => (x.verify === null || x.verify === undefined) && x.verifyStatus !== 'verifying').length,
    pending: list.filter((x) => x.verify === null || x.verify === undefined).length,
  }
})

// ===== Helpers =====
function formatSize(bytes: number): string {
  if (!bytes) return ''
  if (bytes < 1024) return bytes + 'B'
  if (bytes < 1048576) return (bytes / 1024).toFixed(1) + 'KB'
  if (bytes < 1073741824) return (bytes / 1048576).toFixed(1) + 'MB'
  return (bytes / 1073741824).toFixed(2) + 'GB'
}

function sanitizeQuery(value: string) {
  return String(value || '')
    .replace(/\((19|20)\d{2}\)/g, '')
    .trim()
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms))

// ===== Search =====
async function doSearch(deep: 0 | 1, force = false, refresh = search.searched) {
  const q = sanitizeQuery(query.value)
  if (q.length < 2 || !props.visible) return
  const req = searchRequest.start()
  activeSearch = req
  selectedUrls.value = new Map()
  if (!sourceHealth.value && !probingHealth.value) void loadSourceHealth()
  search.loading = true
  search.searched = true
  search.deep = deep
  search.message = ''
  search.items = []
  selectedSource.value = 'all'
  selectedDrive.value = 'all'
  visibleCount.value = PAGE_SIZE
  pushHistory(q)
  try {
    const res = await fetchTaskSuggestions(q, deep, props.driveType, null, props.driveTypes, force, {
      signal: req.signal, refresh,
      tmdb_id: props.tmdbId,
      media_type: props.mediaType,
      season: props.season,
    })
    if (!req.current() || !props.visible) return
    search.message = String(res?.message || '').trim()
    search.items = (res?.data || [])
      .filter((x) => x && x.shareurl)
      .map((x) => ({ ...x, verify: null, verifyStatus: 'unverified' as const }))
    if (search.items.length) {
      void verifyItems(req, search.items.slice(0, PREVERIFY_TOP_N))
    }
  } catch (err) {
    if (!req.ignore(err) && props.visible) search.message = '搜索失败，请稍后重试'
  } finally {
    if (req.current() && props.visible) search.loading = false
  }
}

// ===== Verify（首轮轻量预验 Top 8；点击“验证剩余”仅验当前筛选结果未验证项）=====
async function verifyRemainingFiltered() {
  if (search.verifying) return
  const targets = filteredItems.value.filter(
    (x) => (x.verify === null || x.verify === undefined) && x.verifyStatus !== 'verifying',
  )
  if (!targets.length) return
  if (activeSearch?.current()) await verifyItems(activeSearch, targets)
}

async function verifyItems(req: ReturnType<typeof searchRequest.start>, targetItems: TaskSuggestionItem[]) {
  const pendingItems = targetItems.filter((x) => x.shareurl && (x.verify === null || x.verify === undefined))
  if (!pendingItems.length) return
  search.verifying = true
  for (const it of pendingItems) {
    it.verifyStatus = 'verifying'
  }
  const dedup = Array.from(new Set(pendingItems.map((x) => x.shareurl)))

  const byDrive = new Map<string, string[]>()
  const unknown: string[] = []
  for (const url of dedup) {
    const dt = detectDriveTypeByUrl(url)
    if (!dt) {
      unknown.push(url)
      continue
    }
    const list = byDrive.get(String(dt)) || []
    list.push(url)
    byDrive.set(String(dt), list)
  }

  const driveGroups = [...byDrive.entries()].map(([drive_type, shareurls]) => ({ drive_type, shareurls }))
  driveGroups.sort((a, b) => a.drive_type.localeCompare(b.drive_type))

  for (const { shareurls } of driveGroups) {
    if (!req.current() || !props.visible) return
    const urlSet = new Set(shareurls)
    try {
      const res = await verifyTaskSuggestions(shareurls, null, req.signal)
      if (!req.current() || !props.visible) return
      const mapping = new Map((res.items || []).map((it) => [it.shareurl, it]))
      for (const it of search.items) {
        if (!it.shareurl || !urlSet.has(it.shareurl)) continue
        const row = mapping.get(it.shareurl)
        if (row) {
          it.verify = Boolean(row.ok)
          it.verifyStatus = 'verified'
          if (row.max_file_size) it.maxFileSize = Number(row.max_file_size) || null
        } else if (it.verifyStatus === 'verifying') {
          it.verifyStatus = 'unverified'
        }
      }
      markLargestAndSort(search.items)
    } catch (err) {
      if (!req.current() || !props.visible) return
      if (isSearchCanceled(err, req.signal)) break
      for (const it of search.items) {
        if (it.shareurl && urlSet.has(it.shareurl) && it.verifyStatus === 'verifying') {
          it.verifyStatus = 'unverified'
        }
      }
      if (!search.message) {
        search.message = '部分链接实时校验暂时不可用，仍可直接点击条目选用或预览'
      }
    }
    await sleep(120 + Math.floor(Math.random() * 180))
  }

  for (const url of unknown) {
    if (!req.current() || !props.visible) return
    try {
      await previewShare({ shareurl: url, max_items: 1 }, req.signal)
      if (!req.current() || !props.visible) return
      for (const it of search.items) {
        if (it.shareurl === url) {
          it.verify = true
          it.verifyStatus = 'verified'
        }
      }
    } catch (err) {
      if (!req.current() || !props.visible) return
      if (isSearchCanceled(err, req.signal)) break
      for (const it of search.items) {
        if (it.shareurl === url) {
          it.verify = false
          it.verifyStatus = 'verified'
        }
      }
    }
  }

  if (req.current() && props.visible) {
    for (const it of search.items) {
      if (it.verifyStatus === 'verifying') {
        it.verifyStatus = it.verify === null || it.verify === undefined ? 'unverified' : 'verified'
      }
    }
    markLargestAndSort(search.items)
    search.verifying = false
  }
}

function markLargestAndSort(items: TaskSuggestionItem[]) {
  const sizes = items.map((x) => Number(x.maxFileSize) || 0)
  const max = sizes.length ? Math.max(...sizes) : 0
  for (const it of items) it.isLargest = max > 0 && (Number(it.maxFileSize) || 0) === max
  // 保留后端 (priority, -rank_score) 主序，仅同优先级同分时按 -maxFileSize 破平局；已失效沉底
  search.items = [...items].sort((a, b) => {
    const invA = a.verify === false ? 1 : 0
    const invB = b.verify === false ? 1 : 0
    if (invA !== invB) return invA - invB
    const prioA = Number(a.priority ?? 100)
    const prioB = Number(b.priority ?? 100)
    if (prioA !== prioB) return prioA - prioB
    const scoreA = Number(a.rank_score ?? 0)
    const scoreB = Number(b.rank_score ?? 0)
    if (scoreA !== scoreB) return scoreB - scoreA
    return (Number(b.maxFileSize) || 0) - (Number(a.maxFileSize) || 0)
  })
}

// ===== Interaction =====
function selectItem(item: TaskSuggestionItem) {
  if (props.multiSelect) {
    toggleSelect(item)
    return
  }
  emit('select', item)
  close()
}

function close() {
  cancelAll()
  emit('update:visible', false)
}

function openSearchSourceSettings() {
  close()
  void router.push('/settings?section=engines&sub=search')
}

function onListScroll() {
  const el = listRef.value
  if (!el) return
  if (el.scrollTop + el.clientHeight >= el.scrollHeight - 80 && visibleCount.value < filteredItems.value.length) {
    visibleCount.value += PAGE_SIZE
  }
}

function applyHistory(q: string) {
  query.value = q
  doSearch(0)
}

watch([selectedSource, selectedDrive], () => {
  visibleCount.value = PAGE_SIZE
  if (listRef.value) listRef.value.scrollTop = 0
})

watch(query, () => {
  cancelAll()
  search.items = []
  search.searched = false
  search.message = ''
  selectedUrls.value = new Map()
}, { flush: 'sync' })

watch(
  [() => props.visible, () => props.initialQuery],
  ([val]) => {
    if (val) {
      query.value = sanitizeQuery(props.initialQuery || '')
      search.items = []
      search.message = ''
      search.searched = false
      selectedSource.value = 'all'
      selectedDrive.value = 'all'
      visibleCount.value = PAGE_SIZE
      selectedUrls.value = new Map()
      addedBackupUrls.value = new Set()
      lastPreviewedUrl.value = ''
      previewItem.value = null
      previewVisible.value = false
      history.value = loadHistory()
      void loadSourceHealth()
      if (query.value.length >= 2) void doSearch(0)
    } else {
      cancelAll()
      sourceHealth.value = null
      previewVisible.value = false
    }
  },
  { immediate: true, flush: 'sync' },
)
</script>

<template>
  <BaseModal
    :open="visible"
    hide-header
    width="max-w-3xl"
    z-class="z-[90]"
    content-class="h-[92dvh] sm:h-[85dvh]"
    @close="close"
  >
        <!-- Header -->
        <div class="modal-bar flex items-center justify-between border-b border-[hsl(var(--border))] px-4 py-3 sm:px-5">
          <div class="flex items-center gap-2">
            <Search class="h-4 w-4 text-[hsl(var(--primary))]" />
            <h2 class="text-base font-semibold text-[hsl(var(--card-foreground))]">资源搜索</h2>
            <Badge v-if="scopeHint" variant="outline" class="text-[10px]">{{ scopeHint }}</Badge>
            <Badge v-if="multiSelect && selectedItems.length" variant="outline" class="border-[hsl(var(--primary))] text-[10px] text-[hsl(var(--primary))]">已选 {{ selectedItems.length }} 项</Badge>
            <span v-if="search.verifying" class="inline-flex items-center gap-1 text-xs text-[hsl(var(--muted-foreground))]">
              <Loader2 class="h-3 w-3 animate-spin" /> 正在检查链接有效性...
            </span>
          </div>
          <button
            class="icon-action h-8 w-8"
            @click="close"
          >
            <X class="h-4.5 w-4.5" />
          </button>
        </div>

        <!-- Search bar -->
        <div class="modal-bar border-b border-[hsl(var(--border))] px-4 py-3 sm:px-5">
          <div class="flex items-center gap-2">
            <div class="relative flex-1">
              <Input
                ref="inputRef"
                v-model="query"
                placeholder="输入至少 2 个字符搜索资源，如剧名"
                @keydown.enter="doSearch(0)"
              />
            </div>
            <Button size="sm" :disabled="sanitizeQuery(query).length < 2" @click="doSearch(0)">
              <Loader2 v-if="search.loading && search.deep === 0" class="mr-1 h-3.5 w-3.5 animate-spin" />
              <Search v-else class="mr-1 h-3.5 w-3.5" />
              搜索
            </Button>
            <Button size="sm" variant="outline" :disabled="sanitizeQuery(query).length < 2" @click="doSearch(1)">
              <Loader2 v-if="search.loading && search.deep === 1" class="mr-1 h-3.5 w-3.5 animate-spin" />
              深度搜索
            </Button>
          </div>

          <button v-if="search.loading" type="button" class="mt-2 text-xs underline" @click="cancelAll(); search.searched = false">取消搜索</button>
          <!-- Search history -->
          <div v-if="history.length && !search.items.length && !search.loading" class="mt-2.5 flex flex-wrap items-center gap-1.5">
            <History class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            <button
              v-for="h in history"
              :key="h"
              class="rounded-full border border-[hsl(var(--border))] px-2.5 py-0.5 text-xs text-[hsl(var(--muted-foreground))] transition-colors hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))]"
              @click="applyHistory(h)"
            >
              {{ h }}
            </button>
            <button
              class="ml-1 inline-flex items-center gap-0.5 text-xs text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--destructive))]"
              @click="clearHistory"
            >
              <Trash2 class="h-3 w-3" /> 清空
            </button>
          </div>

          <!-- Source / drive filters + stats -->
          <div v-if="search.items.length" class="mt-2.5 space-y-1.5">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="flex flex-wrap items-center gap-1.5">
                <span class="text-[10px] text-[hsl(var(--muted-foreground))]">渠道</span>
                <button
                  class="rounded-full px-2.5 py-0.5 text-xs transition-colors"
                  :class="selectedSource === 'all'
                    ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]'
                    : 'border border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))]'"
                  @click="selectedSource = 'all'"
                >
                  全部 ({{ sourceAllCount }})
                </button>
                <button
                  v-for="opt in sourceOptions"
                  :key="opt.key"
                  class="rounded-full px-2.5 py-0.5 text-xs transition-colors"
                  :class="selectedSource === opt.key
                    ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]'
                    : 'border border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))]'"
                  @click="selectedSource = opt.key"
                >
                  {{ opt.label }} ({{ opt.count }})
                </button>
              </div>
              <div class="flex items-center gap-2 text-xs text-[hsl(var(--muted-foreground))]">
                <span class="inline-flex items-center gap-0.5"><CheckCircle2 class="h-3 w-3 text-green-500" /> {{ stats.valid }}</span>
                <span class="inline-flex items-center gap-0.5"><XCircle class="h-3 w-3 text-red-400" /> {{ stats.invalid }}</span>
                <span v-if="stats.pending" class="inline-flex items-center gap-0.5"><HelpCircle class="h-3 w-3" /> {{ stats.pending }}</span>
                <Button
                  v-if="stats.unverified > 0"
                  size="sm"
                  variant="outline"
                  class="h-6 px-2 text-[11px]"
                  :disabled="search.verifying"
                  @click="verifyRemainingFiltered"
                >
                  验证剩余 {{ stats.unverified }} 条
                </Button>
              </div>
            </div>
            <div class="flex flex-wrap items-center gap-1.5">
              <span class="text-[10px] text-[hsl(var(--muted-foreground))]">网盘</span>
              <button
                class="rounded-full px-2.5 py-0.5 text-xs transition-colors"
                :class="selectedDrive === 'all'
                  ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]'
                  : 'border border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))]'"
                @click="selectedDrive = 'all'"
              >
                全部 ({{ driveAllCount }})
              </button>
              <button
                v-for="opt in driveOptions"
                :key="opt.key"
                class="rounded-full px-2.5 py-0.5 text-xs transition-colors"
                :class="selectedDrive === opt.key
                  ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]'
                  : 'border border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))]'"
                @click="selectedDrive = opt.key"
              >
                {{ opt.label }} ({{ opt.count }})
              </button>
            </div>
          </div>
        </div>

        <!-- R2-37: 搜索源健康状态条 -->
        <div v-if="sourceHealth" class="border-b border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] px-4 py-1.5 text-[11px] sm:px-5">
          <div class="flex flex-wrap items-center gap-2.5">
            <span class="text-[hsl(var(--muted-foreground))]">搜索源状态：</span>
            <span
              v-for="src in sourceHealth.items"
              :key="src.key"
              class="inline-flex items-center gap-1 rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-2 py-0.5"
              :title="src.cooldown_reason || src.message"
            >
              <span
                class="h-1.5 w-1.5 rounded-full"
                :class="!src.enabled
                  ? 'bg-slate-400'
                  : (src.circuit_state === 'open' || (src.cooldown_remaining_s ?? 0) > 0)
                    ? 'bg-rose-500'
                    : src.ok
                      ? 'bg-emerald-500'
                      : 'bg-amber-500'"
              />
              <span>{{ src.display_name }}</span>
              <span
                :class="(src.circuit_state === 'open' || (src.cooldown_remaining_s ?? 0) > 0)
                  ? 'font-medium text-rose-600 dark:text-rose-400'
                  : 'text-[hsl(var(--muted-foreground))]'"
              >
                {{
                  !src.enabled
                    ? '未启用'
                    : (src.circuit_state === 'open' || (src.cooldown_remaining_s ?? 0) > 0)
                      ? `熔断冷却中 · 剩余 ${Math.max(1, Number(src.cooldown_remaining_s || 0))}s`
                      : src.ok
                        ? (src.mode === 'reused_online' ? `复用在线 · ${src.latency_ms}ms` : `${src.latency_ms}ms`)
                        : src.mode === 'no_channels'
                          ? '未选频道'
                          : src.mode === 'session_revoked'
                            ? '会话失效'
                            : src.mode === 'flood_wait'
                              ? '限流退避'
                              : src.mode === 'not_logged_in'
                                ? '未绑定'
                                : '异常'
                }}
              </span>
            </span>
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-2 py-0.5 text-[11px] text-[hsl(var(--muted-foreground))] transition hover:text-[hsl(var(--foreground))] cursor-pointer disabled:opacity-50"
              title="强制试探恢复熔断中的搜索源"
              :disabled="probingHealth"
              @click="loadSourceHealth(true)"
            >
              <RefreshCw class="h-3 w-3" :class="{ 'animate-spin': probingHealth }" />
              <span>重试探活</span>
            </button>
            <div v-if="sourceHealth.healthy_count === 0" class="flex flex-wrap items-center gap-2 text-amber-700 dark:text-amber-300">
              <span>暂无可用搜索源</span>
              <Button v-if="auth.permissions.includes(TASK_WRITE)" size="sm" :disabled="enabling" @click="enableSources">
                一键启用内置免配源
              </Button>
              <button
                type="button"
                data-testid="goto-search-source-settings"
                class="inline-flex items-center gap-1 rounded-full border border-amber-500/40 bg-amber-500/15 px-2.5 py-0.5 text-[11px] font-medium text-amber-800 transition hover:bg-amber-500/25 dark:text-amber-200 cursor-pointer"
                @click="openSearchSourceSettings"
              >
                去配置搜索源 →
              </button>
            </div>
          </div>
        </div>

        <!-- Message -->
        <div
          v-if="search.message"
          class="flex flex-wrap items-center justify-between gap-2 border-b border-amber-500/30 bg-amber-500/10 px-4 py-2 text-xs text-amber-700 dark:text-amber-300 sm:px-5"
        >
          <span>{{ search.message.replace('（如需强制尝试请传 force=true）', '，可选择下方按钮重试') }}</span>
          <button v-if="search.message.includes('出站代理')" type="button" class="underline"
            @click="close(); router.push('/settings?section=system&sub=network')">去配置出站代理 →</button>
          <Button
            v-if="search.message.includes('已按适用网盘跳过') || search.message.includes('force=true')"
            size="sm"
            variant="outline"
            class="h-6 px-2 text-[11px]"
            :disabled="search.loading"
            @click="doSearch(search.deep, true)"
          >
            仍要强制尝试
          </Button>
        </div>

        <!-- Result list -->
        <div ref="listRef" class="flex-1 overflow-y-auto" @scroll.passive="onListScroll">
          <!-- Loading -->
          <div v-if="search.loading" class="flex flex-col items-center justify-center gap-2 py-16 text-sm text-[hsl(var(--muted-foreground))]">
            <Loader2 class="h-6 w-6 animate-spin text-[hsl(var(--primary))]" />
            {{ search.deep === 1 ? '深度搜索中，可能需要较长时间...' : '搜索中...' }}
          </div>

          <!-- Empty -->
          <div v-else-if="search.searched && !filteredItems.length" class="flex flex-col items-center justify-center gap-2 py-16 text-sm text-[hsl(var(--muted-foreground))]">
            <Search class="h-8 w-8 opacity-40" />
            <span>
              {{
                search.items.length
                  ? '当前筛选条件下没有结果，试试其他渠道或网盘'
                  : sourceHealth && sourceHealth.healthy_count === 0
                    ? '当前尚未启用任何可用搜索源，请先配置搜索源后再试'
                    : '未搜索到资源，试试深度搜索或换个关键词'
              }}
            </span>
            <Button
              v-if="!search.items.length && sourceHealth && sourceHealth.healthy_count === 0"
              size="sm"
              variant="outline"
              @click="openSearchSourceSettings"
            >
              去配置搜索源 →
            </Button>
          </div>

          <!-- Idle -->
          <div v-else-if="!search.searched" class="flex flex-col items-center justify-center gap-2 py-16 text-sm text-[hsl(var(--muted-foreground))]">
            <Search class="h-8 w-8 opacity-40" />
            <span>
              {{
                sourceHealth && sourceHealth.healthy_count === 0
                  ? '当前尚未启用可用搜索源，建议先配置 PanSou / CloudSaver / TG / HDHive'
                  : '输入关键词开始搜索，结果来自网络，请自行辨识'
              }}
            </span>
            <Button
              v-if="sourceHealth && sourceHealth.healthy_count === 0"
              size="sm"
              variant="outline"
              @click="openSearchSourceSettings"
            >
              去配置搜索源 →
            </Button>
          </div>

          <!-- Items -->
          <template v-else>
            <div
              v-for="(item, idx) in displayItems"
              :key="`${item.shareurl}-${idx}`"
              class="border-b border-[hsl(var(--border))] px-4 py-2.5 transition-colors last:border-0 hover:bg-[hsl(var(--accent))] sm:px-5"
              :class="[
                multiSelect && item.verify === false ? 'cursor-not-allowed opacity-60' : 'cursor-pointer',
                multiSelect && isSelected(item) ? 'bg-[hsl(var(--accent)/.7)]' : '',
                lastPreviewedUrl && item.shareurl === lastPreviewedUrl ? 'border-l-2 border-l-[hsl(var(--primary))] bg-[hsl(var(--primary)/.06)]' : '',
              ]"
              :title="item.content || ''"
              @click="selectItem(item)"
            >
              <div class="flex flex-col gap-1.5 sm:flex-row sm:items-center sm:justify-between sm:gap-2">
                <div class="flex min-w-0 flex-1 items-center gap-1.5">
                  <component
                    v-if="multiSelect"
                    :is="isSelected(item) ? CheckSquare : Square"
                    class="h-3.5 w-3.5 shrink-0"
                    :class="isSelected(item) ? 'text-[hsl(var(--primary))]' : 'text-[hsl(var(--muted-foreground))]'"
                  />
                  <CheckCircle2 v-if="item.verify === true" class="h-3.5 w-3.5 shrink-0 text-green-500" />
                  <XCircle v-else-if="item.verify === false" class="h-3.5 w-3.5 shrink-0 text-red-400" />
                  <Loader2 v-else-if="item.verifyStatus === 'verifying'" class="h-3.5 w-3.5 shrink-0 animate-spin text-[hsl(var(--muted-foreground))]" />
                  <span
                    v-else
                    class="inline-flex shrink-0 items-center rounded border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.5)] px-1 py-0.2 text-[10px] text-[hsl(var(--muted-foreground))]"
                  >
                    待验
                  </span>
                  <DriveIcon :code="item.drive_type || itemDriveType(item)" size="xs" />
                  <span class="truncate text-sm font-medium text-[hsl(var(--foreground))]">{{ item.taskname || item.content }}</span>
                  <Badge
                    v-if="lastPreviewedUrl && item.shareurl === lastPreviewedUrl"
                    variant="outline"
                    class="shrink-0 border-[hsl(var(--primary)/0.45)] text-[10px] text-[hsl(var(--primary))]"
                  >
                    刚看过
                  </Badge>
                  <Badge
                    v-if="addedBackupUrls.has(item.shareurl)"
                    variant="outline"
                    class="shrink-0 border-emerald-500/40 bg-emerald-500/10 text-[10px] text-emerald-700 dark:text-emerald-300"
                  >
                    已添备用
                  </Badge>
                </div>
                <div class="flex min-w-0 flex-wrap items-center gap-1 sm:shrink-0 sm:justify-end sm:pl-0" :class="multiSelect ? 'pl-5' : ''">
                  <Badge v-if="item.quality_label" variant="outline" class="shrink-0 border-violet-300 bg-violet-500/10 text-[10px] text-violet-700 dark:text-violet-300">
                    {{ item.quality_label }}
                  </Badge>
                  <Badge v-if="item.episode_hint" variant="outline" class="shrink-0 border-emerald-300 bg-emerald-500/10 text-[10px] text-emerald-700 dark:text-emerald-300">
                    {{ item.episode_hint }}
                  </Badge>
                  <Badge v-if="item.requires_offline" variant="outline" class="shrink-0 border-pink-300 bg-pink-500/10 text-[10px] text-pink-600 dark:text-pink-300">
                    需离线下载
                  </Badge>
                  <Badge v-if="(item.group_size || 1) > 1" variant="outline" class="shrink-0 border-sky-300 bg-sky-500/10 text-[10px] text-sky-600 dark:text-sky-300">
                    {{ item.group_size }} 个网盘
                  </Badge>
                  <Badge v-if="item.priority != null && item.priority < 100" variant="outline" class="shrink-0 border-amber-300 bg-amber-500/10 text-[10px] text-amber-600 dark:text-amber-300">
                    优先级 {{ item.priority }}
                  </Badge>
                  <Badge v-if="item.isLargest" variant="outline" class="shrink-0 border-amber-200 bg-amber-50 text-[10px] text-amber-600">最大</Badge>
                  <span v-if="item.maxFileSize" class="shrink-0 text-[10px] text-[hsl(var(--muted-foreground))]">{{ formatSize(item.maxFileSize) }}</span>
                  <Badge
                    v-for="src in itemDisplaySources(item)"
                    :key="src.key"
                    variant="outline"
                    class="shrink-0 text-[10px]"
                  >{{ src.label }}</Badge>
                  <button
                    class="icon-action h-6 w-auto shrink-0 gap-0.5 px-1.5 text-[10px]"
                    title="预览分享内容"
                    @click.stop="openItemPreview(item)"
                  >
                    <Eye class="h-3 w-3" /> 预览
                  </button>
                </div>
              </div>
              <a
                v-if="safeExternalShareUrl(item.shareurl)"
                :href="safeExternalShareUrl(item.shareurl)"
                target="_blank"
                rel="noopener noreferrer"
                class="mt-0.5 block truncate text-xs text-[hsl(var(--primary))] hover:underline"
                @click.stop
              >{{ item.shareurl }}</a>
              <span
                v-else
                class="mt-0.5 block truncate text-xs text-[hsl(var(--muted-foreground))]"
              >{{ item.shareurl }}</span>
              <div v-if="item.alternatives && item.alternatives.length" class="mt-1 flex flex-wrap items-center gap-1.5 text-[10px] text-[hsl(var(--muted-foreground))]" @click.stop>
                <span>同资源其他网盘：</span>
                <button
                  v-for="(alt, aIdx) in item.alternatives"
                  :key="`${alt.shareurl}-${aIdx}`"
                  type="button"
                  class="inline-flex items-center gap-1 rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--muted)/.5)] px-2 py-0.5 hover:border-[hsl(var(--primary))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                  @click="selectItem({ ...item, shareurl: alt.shareurl, drive_type: alt.drive_type, account_name: alt.account_name, priority: alt.priority, source: alt.source || item.source })"
                >
                  <DriveIcon :code="alt.drive_type" size="xs" />
                  <span>{{ alt.account_name || getDriveTypeLabel(alt.drive_type || '') }}</span>
                  <span v-if="alt.priority != null" class="opacity-70">优先级 {{ alt.priority }}</span>
                </button>
              </div>
              <div v-if="item.content || item.datetime || item.channel || item.shareurl" class="mt-0.5 flex items-center gap-2 overflow-hidden">
                <span class="shrink-0 text-[10px] text-[hsl(var(--muted-foreground))]">{{ getDriveTypeLabel(itemDriveType(item)) }}</span>
                <span v-if="item.datetime" class="shrink-0 text-[10px] text-[hsl(var(--muted-foreground))]">{{ item.datetime }}</span>
                <span v-if="item.channel" class="shrink-0 text-[10px] text-[hsl(var(--muted-foreground))]">{{ item.channel }}</span>
                <span v-if="item.content" class="truncate text-[10px] text-[hsl(var(--muted-foreground))]">{{ item.content }}</span>
              </div>
            </div>

            <!-- Load more hint -->
            <div v-if="displayItems.length < filteredItems.length" class="py-2.5 text-center text-xs text-[hsl(var(--muted-foreground))]">
              下拉加载更多（{{ displayItems.length }}/{{ filteredItems.length }}）
            </div>
          </template>
        </div>

        <!-- Footer -->
        <div
          class="modal-bar flex flex-wrap items-center justify-between gap-2 border-t border-[hsl(var(--border))] px-4 pt-2.5 text-xs text-[hsl(var(--muted-foreground))] sm:px-5 sm:py-2.5"
          style="padding-bottom: max(0.75rem, env(safe-area-inset-bottom, 0px))"
        >
          <span v-if="multiSelect">共 {{ stats.total }} 条结果，已选 {{ selectedItems.length }} 项</span>
          <span v-else>共 {{ stats.total }} 条结果，点击条目填入分享链接</span>
          <div class="flex items-center gap-2">
            <template v-if="multiSelect">
              <Button
                v-for="act in (actions || [])"
                :key="act.key"
                size="sm"
                :disabled="actionDisabled(act)"
                @click="runAction(act)"
              >
                {{ act.label }}
              </Button>
            </template>
            <Button size="sm" variant="ghost" @click="close">关闭</Button>
          </div>
        </div>
  </BaseModal>

  <!-- 逐条详情预览：看文件与重命名预览的同时，支持直接替换主链接 / 添加到备用链接（并自动带入选中的子目录） -->
  <SharePreviewDialog
    v-model:visible="previewVisible"
    :shareurl="previewUrl"
    :title="previewItem?.taskname || previewItem?.content || ''"
    :readonly="true"
    :preview-context="previewContext"
    :share-actions="previewShareActions"
    :show-select-toggle="Boolean(multiSelect && previewItem && previewItem.verify !== false)"
    :selected="Boolean(previewItem && isSelected(previewItem))"
    :z-index="110"
    @share-action="handlePreviewShareAction"
    @toggle-select="handlePreviewToggleSelect"
  />
</template>
