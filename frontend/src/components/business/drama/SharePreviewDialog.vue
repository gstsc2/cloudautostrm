<script setup lang="ts">
import { ref, computed, watch } from 'vue'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { X, Folder, FileText, ArrowUp, RefreshCw, ChevronLeft, ChevronRight, Loader2, CheckSquare, Square, MinusSquare, Download } from 'lucide-vue-next'
import { previewShare } from '@/api/tasks'
import type { SharePreviewItem } from '@/types/tasks'

/** 分享链接预览上下文：透传给 previewShare 以复算重命名预览（name_re） */
export interface SharePreviewContext {
  taskname?: string
  pattern?: string | null
  replace?: string | null
  sort_index?: number | null
  savepath?: string | null
  ignore_extension?: boolean | null
  update_subdir?: string | null
  startfid?: string | null
  tmdb_id?: number | null
  tmdb_media_type?: string | null
  account_name?: string | null
  variety_episode_mode?: string | null
  variety_extra_policy?: string | null
  custom_naming_template_id?: string | null
  exclude_keywords?: string[] | string | null
  tmdb_season_skip_unmatched?: boolean
  allow_archives?: boolean
}

/** 预览详情弹窗底部直达动作（如：替换主链接 / 添加到备用链接） */
export interface SharePreviewAction {
  key: string
  label: string
  variant?: 'default' | 'outline' | 'secondary'
}

interface Props {
  visible: boolean
  shareurl: string
  /** 可选标题（如资源搜索条目名），便于用户确认当前正在查看哪条链接 */
  title?: string
  /** 只读模式：隐藏"使用当前文件夹"，仅浏览内容与重命名结果 */
  readonly?: boolean
  previewContext?: SharePreviewContext | null
  /** 可选：详情底部直达按钮（例如：替换主链接 / 添加到备用链接） */
  shareActions?: SharePreviewAction[] | null
  /** 可选：在详情底部展示多选勾选切换按钮 */
  showSelectToggle?: boolean
  selected?: boolean
  /** 可选：允许勾选当前目录中的具体文件执行「仅转存选中」或「从最小选中集起追」 */
  selectableFiles?: boolean
  zIndex?: number
}

const props = withDefaults(defineProps<Props>(), {
  title: '',
  readonly: false,
  previewContext: null,
  shareActions: null,
  showSelectToggle: false,
  selected: false,
  selectableFiles: false,
  zIndex: 100,
})

export interface SharePreviewTransferSelectedPayload {
  fids: string[]
  items: SharePreviewItem[]
  shareurl: string
  passcode?: string
  root: boolean
  pdir_fid?: string
  dir_name?: string
}

const emit = defineEmits<{
  'update:visible': [val: boolean]
  /** 非只读模式下"使用当前文件夹"：root=true 表示选择分享根目录 */
  'pick-folder': [payload: { root: boolean; pdir_fid?: string; name?: string }]
  /** 首次加载完成（供调用方做任务名回填等） */
  loaded: [items: SharePreviewItem[]]
  /** 预览使用手工填写提取码成功后回写给调用方（修复 139 等带密码链接预览成功但转存报提取码非法） */
  'passcode-applied': [passcode: string]
  /** 详情页直达动作：自动携带当前进入的子目录 fid（若有） */
  'share-action': [payload: { key: string; shareurl: string; pdir_fid?: string | null; dir_name?: string | null }]
  /** 切换当前链接勾选态 */
  'toggle-select': []
  /** 一次性仅转存勾选的文件 */
  'transfer-selected': [payload: SharePreviewTransferSelectedPayload]
  /** 按勾选文件中的最小集号回填「仅转存此集之后」(only_after_episode = minEp - 1) */
  'set-only-after': [payload: { only_after_episode: number; start_episode: number }]
}>()

const PAGE_SIZE = 20

const previewing = ref(false)
const error = ref('')
const items = ref<SharePreviewItem[]>([])
const total = ref(0)
const page = ref(1)
const dirStack = ref<{ pdir_fid: string; name: string }[]>([])
const forcedRoot = ref(false)
const passcodeInput = ref('')
const passcodeDirty = ref(false)
const selectedFids = ref<Set<string>>(new Set())

const selectableFileItems = computed(() =>
  items.value.filter((it) => !it.is_dir && Boolean(String(it.fid || '').trim())),
)
const selectedFileItems = computed(() =>
  selectableFileItems.value.filter((it) => selectedFids.value.has(String(it.fid))),
)
const selectedCount = computed(() => selectedFileItems.value.length)
const allFilesSelected = computed(
  () => selectableFileItems.value.length > 0 && selectedCount.value === selectableFileItems.value.length,
)
const someFilesSelected = computed(
  () => selectedCount.value > 0 && selectedCount.value < selectableFileItems.value.length,
)

function extractEpisodeNum(item: SharePreviewItem): number | null {
  const candidates = [String(item.file_name_re || ''), String(item.name || '')]
  for (const raw of candidates) {
    if (!raw) continue
    const se = raw.match(/[Ss]\d{1,2}[\s._-]*[Ee](\d{1,4})\b/)
    if (se) return Number(se[1])
    const ep = raw.match(/(?<![A-Za-z0-9])(?:EP|E)(\d{1,4})(?![A-Za-z0-9])/i)
    if (ep) return Number(ep[1])
    const cn = raw.match(/第\s*(\d{1,4})\s*[集话話期]/)
    if (cn) return Number(cn[1])
    const lead = raw.match(/^\s*(\d{1,3})\s*[—–\-_.\s]/)
    if (lead) {
      const n = Number(lead[1])
      if (n > 0 && n < 1900) return n
    }
  }
  return null
}

const minSelectedEpisode = computed<number | null>(() => {
  let minVal: number | null = null
  for (const item of selectedFileItems.value) {
    const ep = extractEpisodeNum(item)
    if (ep !== null && ep > 0 && (minVal === null || ep < minVal)) {
      minVal = ep
    }
  }
  return minVal
})

function isItemSelected(item: SharePreviewItem): boolean {
  return !item.is_dir && Boolean(item.fid) && selectedFids.value.has(String(item.fid))
}

function toggleItemSelect(item: SharePreviewItem) {
  if (!props.selectableFiles || item.is_dir || !item.fid) return
  const fid = String(item.fid)
  const next = new Set(selectedFids.value)
  if (next.has(fid)) {
    next.delete(fid)
  } else {
    next.add(fid)
  }
  selectedFids.value = next
}

function toggleSelectAllFiles() {
  if (!props.selectableFiles || !selectableFileItems.value.length) return
  if (allFilesSelected.value) {
    selectedFids.value = new Set()
  } else {
    selectedFids.value = new Set(selectableFileItems.value.map((it) => String(it.fid)))
  }
}

function clearFileSelection() {
  selectedFids.value = new Set()
}

function triggerTransferSelected() {
  if (!selectedFileItems.value.length) return
  const current = dirStack.value.at(-1)
  const trimmedCode = passcodeInput.value.trim()
  emit('transfer-selected', {
    fids: selectedFileItems.value.map((it) => String(it.fid)),
    items: [...selectedFileItems.value],
    shareurl: String(props.shareurl || '').trim(),
    passcode: trimmedCode || undefined,
    root: forcedRoot.value && dirStack.value.length === 0,
    pdir_fid: current?.pdir_fid,
    dir_name: current?.name,
  })
}

function triggerSetOnlyAfter() {
  const minEp = minSelectedEpisode.value
  if (minEp === null || minEp <= 1) return
  emit('set-only-after', {
    only_after_episode: minEp - 1,
    start_episode: minEp,
  })
}

const totalPages = computed(() => Math.max(1, Math.ceil(items.value.length / PAGE_SIZE)))
const pageItems = computed(() => {
  const start = (page.value - 1) * PAGE_SIZE
  return items.value.slice(start, start + PAGE_SIZE)
})

/** 当前 shareurl 是否已定位到子目录（带 fid 参数） */
const shareurlHasFid = computed(() => {
  const raw = String(props.shareurl || '').trim()
  return /[?&#]fid=/i.test(raw) || /#\/list\/share\//i.test(raw)
})

const hasPattern = computed(() => Boolean(String(props.previewContext?.pattern || '').trim()))

function formatSize(bytes: number): string {
  if (!bytes) return ''
  if (bytes < 1024) return bytes + 'B'
  if (bytes < 1048576) return (bytes / 1024).toFixed(1) + 'KB'
  if (bytes < 1073741824) return (bytes / 1048576).toFixed(1) + 'MB'
  return (bytes / 1073741824).toFixed(2) + 'GB'
}

import { parseServerDate } from '@/lib/datetime'

function formatTime(ts: any): string {
  if (!ts) return '-'
  try {
    const d = parseServerDate(ts)
    if (!d) return '-'
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')} ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
  } catch { return '-' }
}

function buildParams(overrides: Record<string, any> = {}) {
  const ctx = props.previewContext || {}
  const trimmedCode = passcodeInput.value.trim()
  return {
    shareurl: String(props.shareurl || '').trim(),
    passcode: trimmedCode || undefined,
    account_name: ctx.account_name ?? undefined,
    max_items: 200,
    taskname: ctx.taskname || undefined,
    pattern: ctx.pattern || undefined,
    replace: ctx.replace || undefined,
    sort_index: ctx.sort_index ?? undefined,
    savepath: ctx.savepath || undefined,
    ignore_extension: ctx.ignore_extension ?? undefined,
    update_subdir: ctx.update_subdir || undefined,
    startfid: ctx.startfid || undefined,
    tmdb_id: ctx.tmdb_id ?? undefined,
    tmdb_media_type: ctx.tmdb_media_type || undefined,
    variety_episode_mode: ctx.variety_episode_mode || undefined,
    variety_extra_policy: ctx.variety_extra_policy || undefined,
    custom_naming_template_id: ctx.custom_naming_template_id || undefined,
    exclude_keywords: ctx.exclude_keywords ?? undefined,
    tmdb_season_skip_unmatched: Boolean(ctx.tmdb_season_skip_unmatched),
    allow_archives: Boolean(ctx.allow_archives),
    ...overrides,
  }
}

async function loadDir(pdirFid?: string, opts: { emitLoaded?: boolean } = {}) {
  const url = String(props.shareurl || '').trim()
  if (!url) return
  previewing.value = true
  error.value = ''
  selectedFids.value = new Set()
  try {
    const pdirParam = pdirFid || (forcedRoot.value ? '' : null)
    const res = await previewShare(buildParams({ pdir_fid: pdirParam }))
    const list = res.items || []
    items.value = list
    total.value = list.length
    page.value = 1
    const usedCode = passcodeInput.value.trim()
    if (usedCode && passcodeDirty.value) {
      emit('passcode-applied', usedCode)
      passcodeDirty.value = false
    }
    if (opts.emitLoaded) emit('loaded', list)
  } catch (e: any) {
    error.value = e?.message || '预览失败'
    items.value = []
    total.value = 0
  } finally {
    previewing.value = false
  }
}

async function refresh() {
  const pdirFid = dirStack.value.length > 0 ? dirStack.value[dirStack.value.length - 1].pdir_fid : undefined
  await loadDir(pdirFid)
}

async function enterDir(item: SharePreviewItem) {
  if (!item.is_dir) return
  dirStack.value.push({ pdir_fid: item.fid, name: item.name })
  await loadDir(item.fid)
}

function goBack() {
  dirStack.value.pop()
  const last = dirStack.value.length > 0 ? dirStack.value[dirStack.value.length - 1].pdir_fid : undefined
  loadDir(last)
}

function goRoot() {
  dirStack.value = []
  forcedRoot.value = true
  loadDir(undefined)
}

function pickCurrentFolder() {
  if (props.readonly) return
  if (forcedRoot.value && dirStack.value.length === 0) {
    emit('pick-folder', { root: true })
    return
  }
  const current = dirStack.value.at(-1)
  if (current) {
    emit('pick-folder', { root: false, pdir_fid: current.pdir_fid, name: current.name })
  }
}

function close() {
  emit('update:visible', false)
}

function triggerShareAction(key: string) {
  const current = dirStack.value.at(-1)
  emit('share-action', {
    key,
    shareurl: String(props.shareurl || '').trim(),
    pdir_fid: current?.pdir_fid || null,
    dir_name: current?.name || null,
  })
}

const hasFooterActions = computed(() => Boolean((props.shareActions && props.shareActions.length) || props.showSelectToggle))

watch(
  () => props.shareurl,
  () => {
    passcodeInput.value = ''
    passcodeDirty.value = false
  },
)

watch(
  () => props.visible,
  (val) => {
    if (val) {
      items.value = []
      total.value = 0
      page.value = 1
      dirStack.value = []
      forcedRoot.value = false
      error.value = ''
      passcodeInput.value = ''
      passcodeDirty.value = false
      loadDir(undefined, { emitLoaded: true })
    } else {
      passcodeInput.value = ''
      passcodeDirty.value = false
    }
  },
)
</script>

<template>
  <Teleport to="body">
    <div v-if="visible" class="fixed inset-0 flex items-end justify-center p-0 sm:items-center sm:p-4" :style="{ zIndex }">
      <div class="modal-backdrop absolute inset-0" @click="close" />
      <div class="modal-surface relative z-10 flex max-h-[90dvh] w-full max-w-[720px] flex-col overflow-hidden rounded-t-[24px] rounded-b-none sm:max-h-[82dvh] sm:rounded-[28px]">
        <div class="modal-bar flex items-center justify-between gap-2 border-b border-[hsl(var(--border))] px-4 py-3 sm:px-5">
          <div class="min-w-0">
            <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">分享链接预览（共 {{ total }} 个文件）</h3>
            <p v-if="title" class="mt-0.5 truncate text-xs text-[hsl(var(--muted-foreground))]" :title="title">{{ title }}</p>
          </div>
          <button class="icon-action shrink-0" @click="close">
            <X class="h-4 w-4 text-[hsl(var(--muted-foreground))]" />
          </button>
        </div>
        <!-- Toolbar -->
        <div class="modal-bar flex flex-wrap items-center gap-2 border-b border-[hsl(var(--border))] px-4 py-2 sm:px-5">
          <button class="icon-action" title="刷新" @click="refresh" :disabled="previewing">
            <RefreshCw class="h-4 w-4" :class="previewing ? 'animate-spin' : ''" />
          </button>
          <button v-if="dirStack.length > 0 || shareurlHasFid" class="icon-action w-auto gap-1 px-2 text-xs" @click="goRoot" title="回到分享根目录">
            <Folder class="h-3.5 w-3.5" /> 根目录
          </button>
          <button v-if="dirStack.length > 0" class="icon-action w-auto gap-1 px-2 text-xs" @click="goBack">
            <ArrowUp class="h-3.5 w-3.5" /> 返回上级
          </button>
          <span v-if="dirStack.length > 0" class="text-xs text-[hsl(var(--muted-foreground))] truncate">/ {{ dirStack.map(d => d.name).join(' / ') }}</span>
          <span v-else-if="forcedRoot" class="text-xs text-[hsl(var(--muted-foreground))]">分享根目录</span>
          <span v-else-if="shareurlHasFid" class="text-xs text-[hsl(var(--muted-foreground))]">当前位于指定子目录</span>
          <div class="flex-1" />
          <input
            v-model="passcodeInput"
            @input="passcodeDirty = true"
            type="text"
            maxlength="32"
            placeholder="访问码（可选）"
            class="h-7 w-28 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))] placeholder:text-[hsl(var(--muted-foreground))] focus:outline-none focus:ring-1 focus:ring-[hsl(var(--ring))]"
            @keyup.enter="refresh"
          />
          <Button v-if="!readonly" size="sm" variant="default" @click="pickCurrentFolder" :disabled="!dirStack.length && !forcedRoot">
            使用当前文件夹
          </Button>
        </div>
        <!-- v2.41.4: 未绑定 TMDB 且未设自定义正则时提示为何显示原文件名 -->
        <div
          v-if="!hasPattern && !previewContext?.tmdb_id"
          class="flex items-center gap-2 border-b border-amber-500/20 bg-amber-500/8 px-5 py-1.5 text-[11px] text-amber-700 dark:text-amber-300"
        >
          <span>💡 当前未绑定 TMDB 且未启用正则预设，预览将显示原文件名；在创建弹窗顶部搜索并绑定 TMDB 后，即可按全站与综艺策略实时预览规范重命名。</span>
        </div>
        <!-- Table Header (desktop grid; mobile shows compact select-all bar when selectable) -->
        <div
          class="hidden sm:grid gap-2 items-center px-3 py-2 border-b-2 border-[hsl(var(--border))] text-xs font-medium text-[hsl(var(--muted-foreground))]"
          :class="selectableFiles ? 'grid-cols-[28px_1fr_80px_1fr_120px]' : 'grid-cols-[1fr_80px_1fr_120px]'"
        >
          <button
            v-if="selectableFiles"
            type="button"
            class="flex items-center justify-center text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] disabled:opacity-40"
            :disabled="!selectableFileItems.length"
            :title="allFilesSelected ? '取消全选当前目录文件' : '全选当前目录文件'"
            @click="toggleSelectAllFiles"
          >
            <CheckSquare v-if="allFilesSelected" class="h-4 w-4 text-[hsl(var(--primary))]" />
            <MinusSquare v-else-if="someFilesSelected" class="h-4 w-4 text-[hsl(var(--primary))]" />
            <Square v-else class="h-4 w-4" />
          </button>
          <span>名称</span><span>大小</span><span>重命名预览</span><span>时间</span>
        </div>
        <div
          v-if="selectableFiles && selectableFileItems.length"
          class="flex sm:hidden items-center justify-between px-4 py-2 border-b border-[hsl(var(--border))] text-xs text-[hsl(var(--muted-foreground))]"
        >
          <button type="button" class="inline-flex items-center gap-1.5 font-medium" @click="toggleSelectAllFiles">
            <CheckSquare v-if="allFilesSelected" class="h-4 w-4 text-[hsl(var(--primary))]" />
            <MinusSquare v-else-if="someFilesSelected" class="h-4 w-4 text-[hsl(var(--primary))]" />
            <Square v-else class="h-4 w-4" />
            <span>{{ allFilesSelected ? '取消全选' : '全选当前目录文件' }}</span>
          </button>
          <span>共 {{ pageItems.length }} 项</span>
        </div>
        <!-- Table Body -->
        <div class="flex-1 overflow-y-auto overscroll-y-contain">
          <div v-if="previewing && !items.length" class="flex items-center justify-center py-10">
            <Loader2 class="h-5 w-5 animate-spin text-[hsl(var(--muted-foreground))]" />
          </div>
          <div v-else-if="error" class="py-8 text-center text-xs text-red-500">{{ error }}</div>
          <div v-else-if="!items.length" class="py-8 text-center text-xs text-[hsl(var(--muted-foreground))]">无文件</div>
          <div
            v-for="(item, idx) in pageItems"
            :key="item.fid || idx"
            class="border-b border-[hsl(var(--border))] hover:bg-[hsl(var(--accent)/.5)] text-sm transition-colors"
            :class="[
              'flex flex-col gap-1 px-4 py-2.5 sm:grid sm:gap-2 sm:items-center sm:px-3 sm:py-2',
              selectableFiles ? 'sm:grid-cols-[28px_1fr_80px_1fr_120px]' : 'sm:grid-cols-[1fr_80px_1fr_120px]',
              isItemSelected(item) ? 'bg-[hsl(var(--primary)/0.08)]' : '',
              selectableFiles && !item.is_dir ? 'cursor-pointer' : '',
            ]"
            @click="selectableFiles && !item.is_dir && toggleItemSelect(item)"
          >
            <div v-if="selectableFiles" class="hidden sm:flex items-center justify-center">
              <button
                v-if="!item.is_dir && item.fid"
                type="button"
                class="flex items-center justify-center text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]"
                @click.stop="toggleItemSelect(item)"
              >
                <CheckSquare v-if="isItemSelected(item)" class="h-4 w-4 text-[hsl(var(--primary))]" />
                <Square v-else class="h-4 w-4" />
              </button>
            </div>
            <div class="flex items-center gap-2 min-w-0">
              <button
                v-if="selectableFiles && !item.is_dir && item.fid"
                type="button"
                class="flex sm:hidden shrink-0 items-center justify-center text-[hsl(var(--muted-foreground))]"
                @click.stop="toggleItemSelect(item)"
              >
                <CheckSquare v-if="isItemSelected(item)" class="h-4 w-4 text-[hsl(var(--primary))]" />
                <Square v-else class="h-4 w-4" />
              </button>
              <component :is="item.is_dir ? Folder : FileText" class="h-4 w-4 shrink-0 text-[hsl(var(--muted-foreground))]" />
              <span class="truncate font-medium sm:font-normal" :class="item.is_dir ? 'cursor-pointer text-[hsl(var(--primary))] hover:underline' : ''" @click.stop="item.is_dir ? enterDir(item) : (selectableFiles && toggleItemSelect(item))">{{ item.name }}</span>
              <span class="ml-auto shrink-0 text-[11px] text-[hsl(var(--muted-foreground))] sm:hidden">{{ item.is_dir ? (item.include_items || item.children_count || 0) + '项' : formatSize(item.size || 0) }}</span>
            </div>
            <div class="hidden sm:block text-[hsl(var(--muted-foreground))] text-xs">{{ item.is_dir ? (item.include_items || item.children_count || 0) + '项' : formatSize(item.size || 0) }}</div>
            <div class="truncate text-xs pl-6 sm:pl-0">
              <span v-if="item.file_name_re" class="text-green-600">→ {{ item.file_name_re }}</span>
              <span v-else-if="item.file_name_saved" class="text-[hsl(var(--muted-foreground))]">{{ item.file_name_saved }}</span>
              <span v-else-if="hasPattern" class="text-red-500">×</span>
              <span v-else class="hidden sm:inline text-[hsl(var(--muted-foreground))]">-</span>
            </div>
            <div class="hidden sm:block text-[hsl(var(--muted-foreground))] text-xs">{{ formatTime(item.updated_at) }}</div>
          </div>
        </div>
        <!-- 勾选文件底部动作条：支持一次性仅转存选中文件或自动设置起追集号 -->
        <div
          v-if="selectableFiles && selectedCount > 0"
          class="modal-bar flex flex-wrap items-center justify-between gap-2 border-t border-[hsl(var(--border))] bg-[hsl(var(--primary)/0.06)] px-5 py-2.5"
        >
          <div class="flex items-center gap-2 text-xs text-[hsl(var(--foreground))]">
            <span>已选 <strong>{{ selectedCount }}</strong> / {{ selectableFileItems.length }} 个文件</span>
            <button
              type="button"
              class="text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] underline underline-offset-2"
              @click="clearFileSelection"
            >
              清空
            </button>
          </div>
          <div class="flex flex-wrap items-center gap-2">
            <Button
              v-if="!readonly && minSelectedEpisode !== null && minSelectedEpisode > 1"
              size="sm"
              variant="outline"
              class="h-8 text-xs"
              title="设置任务「仅转存此集之后」，不影响本次一次性转存"
              @click="triggerSetOnlyAfter"
            >
              从第 {{ minSelectedEpisode }} 集起追
            </Button>
            <Button
              size="sm"
              variant="default"
              class="h-8 gap-1 text-xs"
              @click="triggerTransferSelected"
            >
              <Download class="h-3.5 w-3.5" />
              仅转存选中 ({{ selectedCount }})
            </Button>
          </div>
        </div>
        <!-- Pagination -->
        <div v-if="totalPages > 1" class="modal-bar flex items-center justify-center gap-3 border-t border-[hsl(var(--border))] px-5 py-2.5">
          <button class="icon-action" :disabled="page <= 1" @click="page--">
            <ChevronLeft class="h-4 w-4 text-[hsl(var(--foreground))]" />
          </button>
          <span class="text-xs text-[hsl(var(--muted-foreground))]">{{ page }} / {{ totalPages }}</span>
          <button class="icon-action" :disabled="page >= totalPages" @click="page++">
            <ChevronRight class="h-4 w-4 text-[hsl(var(--foreground))]" />
          </button>
        </div>
        <!-- 详情底部直达动作条：查看分享内容后直接替换主链接或添加到备用链接，不必退回列表再找 -->
        <div
          v-if="hasFooterActions"
          class="modal-bar flex flex-wrap items-center justify-between gap-2 border-t border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] px-4 pt-3 sm:px-5 sm:py-3"
          style="padding-bottom: max(0.75rem, env(safe-area-inset-bottom, 0px))"
        >
          <div class="flex min-w-0 items-center gap-1.5 text-xs text-[hsl(var(--muted-foreground))]">
            <Badge v-if="dirStack.length > 0" variant="outline" class="shrink-0 border-[hsl(var(--primary)/0.4)] text-[10px] text-[hsl(var(--primary))]">
              定位子目录：/ {{ dirStack.map(d => d.name).join(' / ') }}
            </Badge>
            <span v-else class="truncate max-w-[240px]" :title="shareurl">{{ shareurl }}</span>
          </div>
          <div class="flex flex-wrap items-center gap-2">
            <Button
              v-if="showSelectToggle"
              size="sm"
              variant="ghost"
              class="h-8 gap-1 text-xs"
              @click="emit('toggle-select')"
            >
              <component :is="selected ? CheckSquare : Square" class="h-3.5 w-3.5" :class="selected ? 'text-[hsl(var(--primary))]' : ''" />
              {{ selected ? '已勾选' : '勾选' }}
            </Button>
            <Button
              v-for="act in (shareActions || [])"
              :key="act.key"
              size="sm"
              :variant="act.variant || 'default'"
              class="h-8 text-xs"
              @click="triggerShareAction(act.key)"
            >
              {{ act.label }}
            </Button>
          </div>
        </div>
      </div>
    </div>
  </Teleport>
</template>
