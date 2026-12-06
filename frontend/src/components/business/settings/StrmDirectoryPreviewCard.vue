<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import {
  AlertTriangle,
  CheckCircle2,
  ChevronRight,
  Copy,
  Database,
  Eye,
  FileCode2,
  FileImage,
  FileJson,
  FileText,
  Folder,
  FolderOpen,
  HardDrive,
  Loader2,
  RefreshCw,
  Search,
  Sparkles,
  X,
} from 'lucide-vue-next'
import {
  fetchStrmDirectoryPreview,
  fetchStrmFilePreview,
  type StrmDirectoryPreviewResult,
  type StrmFilePreviewResult,
  type StrmPreviewAccountCacheItem,
  type StrmPreviewFileItem,
} from '@/api/dl302'
import { runDl2PlaybackProbe, type Dl2PlaybackProbeResult } from '@/api/dl2Probe'
import { refreshDriveAccountLsdirCache } from '@/api/extensions'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SettingCard } from '@/components/ui/setting-card'
import { useToast } from '@/composables/useToast'
import { DRIVE_ACCOUNT_WRITE } from '@/constants/permissions'
import { formatBytes } from '@/lib/capacity'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatTime } from '@/lib/monitorOrganize'
import { useAuthStore } from '@/stores/auth'

const emit = defineEmits<{
  (e: 'jump-sync'): void
  (e: 'jump-config'): void
}>()

const { toast } = useToast()
const auth = useAuthStore()
const canWriteDrive = computed(() => auth.permissions.includes(DRIVE_ACCOUNT_WRITE))

const loading = ref(false)
const view = ref<'disk' | 'planned'>('disk')
const dirPath = ref('')
const searchInput = ref('')
const activeKeyword = ref('')
const data = ref<StrmDirectoryPreviewResult | null>(null)
const refreshingAccountId = ref<number | null>(null)

// 文件详情抽屉/面板状态
const filePreviewLoading = ref(false)
const filePreview = ref<StrmFilePreviewResult | null>(null)
const plannedInlinePreview = ref<StrmPreviewFileItem | null>(null)
const probingStrm = ref(false)
const strmProbeResult = ref<Dl2PlaybackProbeResult | null>(null)

async function handleProbePreviewedStrm() {
  if (!filePreview.value?.rel_path || probingStrm.value) return
  probingStrm.value = true
  strmProbeResult.value = null
  try {
    const res = await runDl2PlaybackProbe({
      strm_rel_path: filePreview.value.rel_path,
      nocache: true,
      probe_upstream: true,
    })
    strmProbeResult.value = res
    if (res.ok) {
      toast.success(`302 播放链探测通过（${res.elapsed_ms} ms · HTTP ${res.stage4_upstream?.http_status ?? 'OK'}）`)
    } else {
      toast.error(res.stage3_resolve?.error || res.stage4_upstream?.error || '302 播放链探测异常')
    }
  } catch (err) {
    toast.error(extractErrorMessage(err, '探测 302 播放链失败'))
  } finally {
    probingStrm.value = false
  }
}

let pollTimer: ReturnType<typeof setTimeout> | null = null
let previewAbort: AbortController | null = null
let previewInFlight = false

function stopPoll() {
  if (pollTimer) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
}

onBeforeUnmount(() => {
  stopPoll()
  previewAbort?.abort()
  previewAbort = null
})

const hasRefreshingAccount = computed(() =>
  Boolean(data.value?.accounts_cache.some((a) => a.status === 'refreshing')),
)

async function loadPreview(opts?: { silent?: boolean }) {
  if (opts?.silent) {
    if (previewInFlight) return
  } else {
    previewAbort?.abort()
    loading.value = true
  }
  const controller = new AbortController()
  previewAbort = controller
  previewInFlight = true
  try {
    const res = await fetchStrmDirectoryPreview(
      {
        dir_path: dirPath.value,
        view: view.value,
        q: activeKeyword.value,
        limit: 150,
      },
      controller.signal,
    )
    if (controller.signal.aborted) return
    data.value = res
    stopPoll()
    if (res.accounts_cache.some((a) => a.status === 'refreshing')) {
      pollTimer = setTimeout(() => void loadPreview({ silent: true }), 2500)
    } else if (res.diff_summary.computing) {
      pollTimer = setTimeout(() => void loadPreview({ silent: true }), 5000)
    }
  } catch (err) {
    if (controller.signal.aborted) return
    if (!opts?.silent) toast.error(extractErrorMessage(err, '加载 STRM 目录预览失败'))
  } finally {
    if (previewAbort === controller) {
      previewInFlight = false
      previewAbort = null
      if (!opts?.silent) loading.value = false
    }
  }
}

function switchView(next: 'disk' | 'planned') {
  if (view.value === next) return
  view.value = next
  dirPath.value = ''
  filePreview.value = null
  plannedInlinePreview.value = null
  void loadPreview()
}

function openDir(path: string) {
  dirPath.value = path
  activeKeyword.value = ''
  searchInput.value = ''
  filePreview.value = null
  plannedInlinePreview.value = null
  void loadPreview()
}

function runSearch() {
  activeKeyword.value = searchInput.value.trim()
  filePreview.value = null
  plannedInlinePreview.value = null
  void loadPreview()
}

function clearSearch() {
  searchInput.value = ''
  activeKeyword.value = ''
  void loadPreview()
}

async function handleRefreshAccountCache(acc: StrmPreviewAccountCacheItem) {
  refreshingAccountId.value = acc.account_id
  try {
    const res = await refreshDriveAccountLsdirCache(acc.account_id, { rescan_static: false })
    if (res.queued) {
      toast.success(`已触发「${acc.account_name}」目录缓存刷新，页面将自动更新状态`)
    } else {
      toast.info(res.reason || `「${acc.account_name}」缓存刷新未入队`)
    }
    await loadPreview({ silent: true })
  } catch (err) {
    toast.error(extractErrorMessage(err, `刷新「${acc.account_name}」目录缓存失败`))
  } finally {
    refreshingAccountId.value = null
  }
}

async function openFile(item: StrmPreviewFileItem) {
  if (item.previewable) {
    plannedInlinePreview.value = null
    filePreviewLoading.value = true
    try {
      filePreview.value = await fetchStrmFilePreview(item.rel_path)
    } catch (err) {
      toast.error(extractErrorMessage(err, '读取文件内容失败'))
    } finally {
      filePreviewLoading.value = false
    }
    return
  }
  // planned 视图下尚未落盘的 .strm，直接展示预期生成的 URL 对照面板
  if (item.kind === 'strm' && item.planned_url) {
    filePreview.value = null
    plannedInlinePreview.value = item
  }
}

async function openSiblingFile(relPath: string) {
  filePreviewLoading.value = true
  try {
    filePreview.value = await fetchStrmFilePreview(relPath)
  } catch (err) {
    toast.error(extractErrorMessage(err, '读取侧车文件失败'))
  } finally {
    filePreviewLoading.value = false
  }
}

async function copyText(text: string | null | undefined, label = '已复制') {
  if (!text) return
  try {
    await navigator.clipboard.writeText(text)
    toast.success(label)
  } catch {
    toast.error('复制失败，请手动选中复制')
  }
}

function accountStatusBadge(status: string): { label: string; cls: string } {
  switch (status) {
    case 'ready':
      return { label: '缓存就绪', cls: 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300' }
    case 'refreshing':
      return { label: '刷新中', cls: 'bg-sky-500/15 text-sky-700 dark:text-sky-300' }
    case 'empty_cache':
      return { label: '缓存为空', cls: 'bg-amber-500/15 text-amber-700 dark:text-amber-300' }
    case 'no_scan_path':
      return { label: '缺扫描路径', cls: 'bg-amber-500/15 text-amber-700 dark:text-amber-300' }
    case 'refresh_failed':
      return { label: '刷新失败', cls: 'bg-rose-500/15 text-rose-600 dark:text-rose-300' }
    case 'unsupported_cookie':
      return { label: '缺网页 Cookie', cls: 'bg-rose-500/15 text-rose-600 dark:text-rose-300' }
    default:
      return { label: status, cls: 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]' }
  }
}

function syncStateBadge(state: string): { label: string; cls: string } {
  switch (state) {
    case 'matched':
      return { label: '已一致', cls: 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300' }
    case 'pending_add':
      return { label: '待生成', cls: 'bg-sky-500/15 text-sky-700 dark:text-sky-300' }
    case 'pending_update':
      return { label: '内容待更新', cls: 'bg-amber-500/15 text-amber-700 dark:text-amber-300' }
    case 'disk_only':
      return { label: '仅磁盘（缓存无）', cls: 'bg-rose-500/15 text-rose-600 dark:text-rose-300' }
    case 'unchecked':
      return { label: '未比对', cls: 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]' }
    default:
      return { label: '伴随侧车', cls: 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]' }
  }
}

onMounted(() => void loadPreview())
</script>

<template>
  <div class="space-y-5">
    <!-- 卡片 1：缓存刷新诊断 & 预期/磁盘对照总览 -->
    <SettingCard
      title="STRM 生成目录预览与缓存刷新对照"
      description="只读核对各网盘目录缓存是否刷新成功、按当前设置预期会生成哪些 .strm 目录与地址，以及磁盘实有文件详情（绝不写盘）"
      :icon="FolderOpen"
    >
      <template #actions>
        <div class="flex flex-wrap items-center gap-2">
          <Button size="sm" variant="outline" :disabled="loading" @click="loadPreview()">
            <RefreshCw class="mr-1 h-3.5 w-3.5" :class="loading || hasRefreshingAccount ? 'animate-spin' : ''" />
            {{ loading ? '刷新中...' : '刷新预览' }}
          </Button>
          <Button size="sm" variant="ghost" @click="emit('jump-sync')">去执行同步</Button>
          <Button size="sm" variant="ghost" @click="emit('jump-config')">去改 STRM 设置</Button>
        </div>
      </template>

      <!-- 当前配置快照条 -->
      <div
        v-if="data"
        class="flex flex-wrap items-center gap-2 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.35)] px-3 py-2 text-[11px] text-[hsl(var(--muted-foreground))]"
      >
        <span>
          根目录：<code class="font-mono text-[hsl(var(--foreground))]">{{ data.config_snapshot.strm_root_dir }}</code>
          <span
            class="ml-1 rounded px-1.5 py-0.5 text-[10px]"
            :class="data.config_snapshot.root_exists ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300' : 'bg-amber-500/15 text-amber-700 dark:text-amber-300'"
          >
            {{ data.config_snapshot.root_exists ? '目录已存在' : '目录尚未创建' }}
          </span>
        </span>
        <span>·</span>
        <span>
          模式：<strong class="text-[hsl(var(--foreground))]">{{ data.config_snapshot.strm_mode === 'independent' ? '独立' : '自动' }}</strong>
          <template v-if="data.config_snapshot.strm_mode === 'independent'">
            / {{ data.config_snapshot.strm_layout === 'flat' ? '扁平目录' : '含账号目录' }}
          </template>
        </span>
        <span>·</span>
        <span class="truncate">
          前缀：<code class="font-mono text-[hsl(var(--foreground))]">{{ data.config_snapshot.strm_prefix_url || '未配置（将按访问地址推断）' }}</code>
        </span>
      </div>

      <!-- 缓存 vs 磁盘差集汇总 -->
      <div v-if="data" class="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-6">
        <div class="rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--card))] p-2.5">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">缓存预期应有</div>
          <div class="mt-0.5 text-base font-bold tabular-nums">{{ data.diff_summary.planned_total }}</div>
        </div>
        <div class="rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--card))] p-2.5">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">磁盘实有 .strm</div>
          <div class="mt-0.5 text-base font-bold tabular-nums">{{ data.diff_summary.disk_total }}</div>
        </div>
        <div class="rounded-xl border border-emerald-500/25 bg-emerald-500/5 p-2.5">
          <div class="text-[11px] text-emerald-600 dark:text-emerald-400">完全一致</div>
          <div class="mt-0.5 text-base font-bold tabular-nums text-emerald-600 dark:text-emerald-400">
            {{ data.diff_summary.matched_count }}
          </div>
        </div>
        <div class="rounded-xl border border-sky-500/25 bg-sky-500/5 p-2.5">
          <div class="text-[11px] text-sky-600 dark:text-sky-400">缓存待生成</div>
          <div class="mt-0.5 text-base font-bold tabular-nums text-sky-600 dark:text-sky-400">
            {{ data.diff_summary.pending_add_count }}
          </div>
        </div>
        <div class="rounded-xl border border-amber-500/25 bg-amber-500/5 p-2.5">
          <div class="text-[11px] text-amber-600 dark:text-amber-400">地址待更新</div>
          <div class="mt-0.5 text-base font-bold tabular-nums text-amber-600 dark:text-amber-400">
            {{ data.diff_summary.pending_update_count }}
          </div>
        </div>
        <div class="rounded-xl border border-rose-500/25 bg-rose-500/5 p-2.5">
          <div class="text-[11px] text-rose-600 dark:text-rose-400">仅磁盘孤儿</div>
          <div class="mt-0.5 text-base font-bold tabular-nums text-rose-600 dark:text-rose-400">
            {{ data.diff_summary.disk_only_count }}
          </div>
        </div>
      </div>

      <!-- 一致性状态提示条 -->
      <div
        v-if="data"
        class="flex flex-wrap items-center justify-between gap-2 rounded-xl border px-3 py-2 text-xs"
        :class="
          data.diff_summary.in_sync && data.diff_summary.disk_total > 0
            ? 'border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300'
            : 'border-amber-500/30 bg-amber-500/10 text-amber-700 dark:text-amber-300'
        "
      >
        <div class="flex items-center gap-2">
          <CheckCircle2 v-if="data.diff_summary.in_sync && data.diff_summary.disk_total > 0" class="h-4 w-4 shrink-0" />
          <Loader2 v-else-if="data.diff_summary.computed === false" class="h-4 w-4 shrink-0 animate-spin" />
          <AlertTriangle v-else class="h-4 w-4 shrink-0" />
          <span v-if="data.diff_summary.computed === false">
            正在后台统计整库缓存与磁盘 STRM 的差异，完成后自动显示（大库可能需要数分钟，期间不影响逐层浏览）。
          </span>
          <span v-else-if="data.diff_summary.planned_total === 0 && data.diff_summary.disk_total === 0">
            当前各网盘目录缓存下暂无可生成媒体文件，请先核对下方「账号目录缓存状态」并点击「刷新缓存」。
          </span>
          <span v-else-if="data.diff_summary.in_sync">
            缓存与磁盘 STRM 完全一致（共 {{ data.diff_summary.disk_total }} 个 .strm，扁平去重跳过 {{ data.diff_summary.collisions }} 个同名重复项）。
          </span>
          <span v-else>
            检测到缓存与磁盘存在差异：待生成 {{ data.diff_summary.pending_add_count }}、待更新 {{ data.diff_summary.pending_update_count }}、仅磁盘 {{ data.diff_summary.disk_only_count }}（可切换到「缓存预期预览」逐项核对，确认无误后再去同步）。
          </span>
        </div>
      </div>

      <!-- 各网盘账号目录缓存刷新诊断 -->
      <div v-if="data" class="space-y-2">
        <div class="flex items-center justify-between text-xs">
          <span class="inline-flex items-center gap-1.5 font-medium text-[hsl(var(--foreground))]">
            <Database class="h-3.5 w-3.5 text-[hsl(var(--primary))]" />
            各网盘账号目录缓存状态（确认缓存是否已刷新成功）
          </span>
          <span v-if="hasRefreshingAccount" class="text-[11px] text-sky-600 dark:text-sky-400">
            检测到账号正在刷新缓存，每 2.5 秒自动更新…
          </span>
        </div>

        <div v-if="!data.accounts_cache.length" class="rounded-xl border border-dashed border-[hsl(var(--border))] p-4 text-center text-xs text-[hsl(var(--muted-foreground))]">
          暂无已启用的支持 302/STRM 的网盘账号
        </div>
        <div v-else class="overflow-x-auto rounded-xl border border-[hsl(var(--border))]">
          <table class="w-full text-left text-xs">
            <thead class="border-b border-[hsl(var(--border))] bg-[hsl(var(--muted))]/45 text-[11px] text-[hsl(var(--muted-foreground))]">
              <tr>
                <th class="px-2.5 py-2 font-medium">账号 / 路由</th>
                <th class="px-2 py-2 font-medium">STRM 扫描路径</th>
                <th class="px-2 py-2 font-medium text-right">视频 / 总缓存</th>
                <th class="px-2 py-2 font-medium">最近缓存刷新</th>
                <th class="px-2 py-2 font-medium">状态</th>
                <th class="px-2.5 py-2 font-medium text-right">操作</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-[hsl(var(--border)/0.7)]">
              <tr v-for="acc in data.accounts_cache" :key="acc.account_id" class="hover:bg-[hsl(var(--muted))]/25">
                <td class="px-2.5 py-2">
                  <div class="flex items-center gap-1.5">
                    <HardDrive class="h-3.5 w-3.5 shrink-0 text-[hsl(var(--muted-foreground))]" />
                    <span class="font-medium text-[hsl(var(--foreground))]">{{ acc.account_name }}</span>
                    <code v-if="acc.route_tag" class="rounded bg-[hsl(var(--muted))] px-1 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
                      {{ acc.route_tag }}
                    </code>
                  </div>
                </td>
                <td class="max-w-[220px] px-2 py-2 font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
                  <span v-if="acc.scan_base_paths.length" class="block truncate" :title="acc.scan_base_paths.join(', ')">
                    {{ acc.scan_base_paths.join(' , ') }}
                  </span>
                  <span v-else class="text-amber-600 dark:text-amber-400">未配置</span>
                </td>
                <td class="whitespace-nowrap px-2 py-2 text-right tabular-nums">
                  <strong class="text-[hsl(var(--foreground))]">{{ acc.cache_media_count }}</strong>
                  <span class="text-[hsl(var(--muted-foreground))]"> / {{ acc.cache_total_entries }}</span>
                </td>
                <td class="whitespace-nowrap px-2 py-2 text-[11px] text-[hsl(var(--muted-foreground))]">
                  {{ acc.last_scanned_at ? formatTime(acc.last_scanned_at) : '从未扫描' }}
                </td>
                <td class="px-2 py-2">
                  <div class="flex flex-col gap-0.5">
                    <span
                      class="inline-flex w-fit items-center gap-1 rounded-full px-2 py-0.5 text-[10px] font-medium"
                      :class="accountStatusBadge(acc.status).cls"
                    >
                      <Loader2 v-if="acc.status === 'refreshing'" class="h-2.5 w-2.5 animate-spin" />
                      {{ accountStatusBadge(acc.status).label }}
                    </span>
                    <span class="max-w-[240px] truncate text-[10px] text-[hsl(var(--muted-foreground))]" :title="acc.status_message">
                      {{ acc.status_message }}
                    </span>
                  </div>
                </td>
                <td class="whitespace-nowrap px-2.5 py-2 text-right">
                  <Button
                    size="sm"
                    variant="outline"
                    class="h-7 px-2 text-[11px]"
                    :disabled="!canWriteDrive || !acc.scan_base_paths.length || acc.status === 'refreshing' || refreshingAccountId === acc.account_id"
                    @click="handleRefreshAccountCache(acc)"
                  >
                    <RefreshCw
                      class="mr-1 h-3 w-3"
                      :class="refreshingAccountId === acc.account_id || acc.status === 'refreshing' ? 'animate-spin' : ''"
                    />
                    刷新缓存
                  </Button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </SettingCard>

    <!-- 卡片 2：交互式 STRM 目录树浏览器 + 文件内容详情 -->
    <SettingCard
      title="STRM 目录结构与文件内容参考"
      description="支持切换「磁盘实有目录」与「缓存预期预览（Dry-Run）」，逐级浏览目录、搜索影片，点击 .strm/.nfo 查看解码后的直链地址与侧车文件"
      :icon="FileCode2"
    >
      <!-- 工具栏：视图切换 + 搜索框 -->
      <div class="flex flex-wrap items-center justify-between gap-3">
        <div class="mp-tabs">
          <button
            type="button"
            class="mp-tab text-xs"
            :class="view === 'disk' ? 'mp-tab--active' : ''"
            @click="switchView('disk')"
          >
            <Folder class="h-3.5 w-3.5" />
            磁盘实有目录（{{ data?.diff_summary.disk_total ?? 0 }}）
          </button>
          <button
            type="button"
            class="mp-tab text-xs"
            :class="view === 'planned' ? 'mp-tab--active' : ''"
            @click="switchView('planned')"
          >
            <Sparkles class="h-3.5 w-3.5" />
            缓存预期预览 · Dry-Run（{{ data?.diff_summary.planned_total ?? 0 }}）
          </button>
        </div>

        <form class="flex items-center gap-1.5" @submit.prevent="runSearch">
          <div class="relative">
            <Search class="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[hsl(var(--muted-foreground))]" />
            <Input
              v-model="searchInput"
              class="h-8 w-56 pl-8 pr-7 text-xs"
              placeholder="搜索片名 / 路径 / 路由（如 /dl2/189）"
            />
            <button
              v-if="searchInput || activeKeyword"
              type="button"
              class="absolute right-2 top-1/2 -translate-y-1/2 text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
              @click="clearSearch"
            >
              <X class="h-3.5 w-3.5" />
            </button>
          </div>
          <Button size="sm" variant="outline" type="submit" class="h-8 px-2.5 text-xs">搜索</Button>
        </form>
      </div>

      <!-- 面包屑导航 -->
      <div v-if="data && !activeKeyword" class="flex flex-wrap items-center gap-1 rounded-lg bg-[hsl(var(--muted)/0.35)] px-3 py-1.5 text-xs">
        <template v-for="(crumb, idx) in data.breadcrumbs" :key="crumb.path">
          <ChevronRight v-if="idx > 0" class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
          <button
            type="button"
            class="rounded px-1.5 py-0.5 transition cursor-pointer"
            :class="
              idx === data.breadcrumbs.length - 1
                ? 'font-semibold text-[hsl(var(--foreground))]'
                : 'text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))]'
            "
            @click="openDir(crumb.path)"
          >
            {{ crumb.name }}
          </button>
        </template>
      </div>
      <div v-else-if="activeKeyword" class="flex items-center justify-between rounded-lg bg-sky-500/10 px-3 py-1.5 text-xs text-sky-700 dark:text-sky-300">
        <span>全目录检索关键字「{{ activeKeyword }}」命中 {{ data?.total_files_in_dir ?? 0 }} 个 .strm 文件</span>
        <button type="button" class="underline cursor-pointer" @click="clearSearch">返回目录浏览</button>
      </div>

      <!-- 目录与文件列表 -->
      <div v-if="loading && !data" class="py-10 text-center text-xs text-[hsl(var(--muted-foreground))]">
        <Loader2 class="mx-auto mb-2 h-5 w-5 animate-spin" />
        正在加载目录预览...
      </div>
      <div v-else-if="data" class="space-y-3">
        <div
          v-if="!data.directories.length && !data.files.length"
          class="rounded-xl border border-dashed border-[hsl(var(--border))] py-10 text-center text-xs text-[hsl(var(--muted-foreground))]"
        >
          <template v-if="view === 'disk' && !data.config_snapshot.root_exists">
            STRM 根目录 <code>{{ data.config_snapshot.strm_root_dir }}</code> 尚未创建。可先切换到上方「缓存预期预览」确认生成结构，再去执行同步生成。
          </template>
          <template v-else-if="activeKeyword">
            未找到匹配「{{ activeKeyword }}」的 .strm 文件
          </template>
          <template v-else>
            当前目录为空
          </template>
        </div>

        <div v-else class="overflow-hidden rounded-xl border border-[hsl(var(--border))]">
          <div class="max-h-[420px] divide-y divide-[hsl(var(--border)/0.65)] overflow-y-auto text-xs">
            <!-- 子目录列表 -->
            <button
              v-for="d in data.directories"
              :key="`dir:${d.rel_path}`"
              type="button"
              class="flex w-full items-center justify-between gap-3 px-3 py-2 text-left transition hover:bg-[hsl(var(--muted)/0.4)] cursor-pointer"
              @click="openDir(d.rel_path)"
            >
              <div class="flex min-w-0 items-center gap-2">
                <Folder class="h-4 w-4 shrink-0 text-amber-500" />
                <span class="truncate font-medium text-[hsl(var(--foreground))]">{{ d.name }}</span>
              </div>
              <div class="flex shrink-0 items-center gap-2 text-[11px] text-[hsl(var(--muted-foreground))]">
                <span>{{ d.strm_count }} 个 .strm</span>
                <span
                  v-if="d.pending_add_count > 0"
                  class="rounded-full bg-sky-500/15 px-1.5 py-0.5 text-[10px] font-medium text-sky-700 dark:text-sky-300"
                >
                  +{{ d.pending_add_count }} 待生成
                </span>
                <span
                  v-if="d.pending_update_count > 0"
                  class="rounded-full bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 dark:text-amber-300"
                >
                  {{ d.pending_update_count }} 待更新
                </span>
                <ChevronRight class="h-3.5 w-3.5 opacity-60" />
              </div>
            </button>

            <!-- 文件列表 -->
            <div
              v-for="f in data.files"
              :key="`file:${f.rel_path}`"
              class="flex flex-col gap-1 px-3 py-2 transition hover:bg-[hsl(var(--muted)/0.3)]"
              :class="
                (filePreview?.rel_path === f.rel_path || plannedInlinePreview?.rel_path === f.rel_path)
                  ? 'bg-[hsl(var(--primary)/0.08)]'
                  : ''
              "
            >
              <div class="flex items-center justify-between gap-2">
                <button
                  type="button"
                  class="flex min-w-0 flex-1 items-center gap-2 text-left"
                  :class="f.previewable || (f.kind === 'strm' && f.planned_url) ? 'cursor-pointer' : 'cursor-default'"
                  @click="openFile(f)"
                >
                  <FileCode2 v-if="f.kind === 'strm'" class="h-4 w-4 shrink-0 text-emerald-500" />
                  <FileJson v-else-if="f.kind === 'mediainfo'" class="h-4 w-4 shrink-0 text-sky-500" />
                  <FileImage v-else-if="f.kind === 'image'" class="h-4 w-4 shrink-0 text-violet-500" />
                  <FileText v-else class="h-4 w-4 shrink-0 text-[hsl(var(--muted-foreground))]" />
                  <span class="truncate font-medium text-[hsl(var(--foreground))]" :title="f.rel_path">
                    {{ activeKeyword ? f.rel_path : f.name }}
                  </span>
                </button>

                <div class="flex shrink-0 flex-wrap items-center gap-1.5">
                  <code v-if="f.route_tag" class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
                    {{ f.route_tag }}
                  </code>
                  <span
                    v-if="f.kind === 'strm'"
                    class="rounded-full px-1.5 py-0.5 text-[10px] font-medium"
                    :class="syncStateBadge(f.sync_state).cls"
                  >
                    {{ syncStateBadge(f.sync_state).label }}
                  </span>
                  <span
                    v-if="f.kind === 'strm' && !f.prefix_ok"
                    class="rounded-full bg-rose-500/15 px-1.5 py-0.5 text-[10px] font-medium text-rose-600 dark:text-rose-300"
                  >
                    前缀异常
                  </span>
                  <span v-if="f.has_nfo" class="rounded bg-emerald-500/10 px-1 py-0.5 text-[10px] text-emerald-600 dark:text-emerald-400">NFO</span>
                  <span v-if="f.has_poster" class="rounded bg-violet-500/10 px-1 py-0.5 text-[10px] text-violet-600 dark:text-violet-400">海报</span>
                  <span v-if="f.has_mediainfo" class="rounded bg-sky-500/10 px-1 py-0.5 text-[10px] text-sky-600 dark:text-sky-400">MediaInfo</span>
                  <span v-if="f.size !== null" class="text-[10px] tabular-nums text-[hsl(var(--muted-foreground))]">
                    {{ formatBytes(f.size) }}
                  </span>
                  <Button
                    v-if="f.previewable || (f.kind === 'strm' && f.planned_url)"
                    size="sm"
                    variant="ghost"
                    class="h-6 px-1.5 text-[11px]"
                    @click="openFile(f)"
                  >
                    <Eye class="mr-1 h-3 w-3" />
                    查看
                  </Button>
                </div>
              </div>

              <!-- .strm 行内直链摘要（已解码便于肉眼核对路径） -->
              <div
                v-if="f.kind === 'strm' && f.decoded_url"
                class="truncate pl-6 font-mono text-[11px] text-[hsl(var(--muted-foreground))]"
                :title="f.decoded_url"
              >
                {{ f.decoded_url }}
              </div>
            </div>
          </div>

          <div
            v-if="data.truncated"
            class="border-t border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] px-3 py-1.5 text-[11px] text-[hsl(var(--muted-foreground))]"
          >
            当前仅展示前 {{ data.files.length }} / {{ data.total_files_in_dir }} 个文件，可使用上方搜索框快速定位具体影片。
          </div>
        </div>

        <!-- 文件内容详情面板（磁盘文件） -->
        <div
          v-if="filePreviewLoading || filePreview"
          class="rounded-xl border border-[hsl(var(--primary)/0.35)] bg-[hsl(var(--card))] p-3.5 space-y-3 text-xs"
        >
          <div class="flex items-start justify-between gap-2">
            <div class="min-w-0">
              <div class="font-semibold text-[hsl(var(--foreground))]">
                文件详情：{{ filePreview?.name || '加载中...' }}
              </div>
              <div v-if="filePreview" class="mt-0.5 truncate font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
                {{ filePreview.rel_path }} · {{ formatBytes(filePreview.size) }}
                <template v-if="filePreview.mtime"> · 更新于 {{ formatTime(filePreview.mtime) }}</template>
              </div>
            </div>
            <Button size="sm" variant="ghost" class="h-7 px-2" @click="filePreview = null">
              <X class="h-3.5 w-3.5" />
            </Button>
          </div>

          <div v-if="filePreviewLoading" class="py-4 text-center text-[hsl(var(--muted-foreground))]">
            <Loader2 class="mx-auto h-4 w-4 animate-spin" />
          </div>

          <template v-else-if="filePreview">
            <!-- .strm 专属直链核对块 -->
            <div v-if="filePreview.kind === 'strm'" class="space-y-2 rounded-lg bg-[hsl(var(--muted)/0.4)] p-2.5">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="flex items-center gap-1.5">
                  <span class="font-medium">STRM 实际写入地址</span>
                  <code v-if="filePreview.route_tag" class="rounded bg-[hsl(var(--background))] px-1.5 py-0.5 text-[10px]">
                    {{ filePreview.route_tag }}
                  </code>
                  <span class="rounded-full px-2 py-0.5 text-[10px] font-medium" :class="syncStateBadge(filePreview.sync_state).cls">
                    {{ syncStateBadge(filePreview.sync_state).label }}
                  </span>
                  <span
                    v-if="!filePreview.prefix_ok"
                    class="rounded-full bg-rose-500/15 px-2 py-0.5 text-[10px] font-medium text-rose-600 dark:text-rose-300"
                  >
                    与当前配置前缀（{{ filePreview.configured_prefix || '未配' }}）不一致
                  </span>
                </div>
                <div class="flex items-center gap-1.5">
                  <Button
                    size="sm"
                    variant="outline"
                    class="h-6 px-2 text-[11px]"
                    :disabled="probingStrm"
                    @click="handleProbePreviewedStrm"
                  >
                    <Loader2 v-if="probingStrm" class="mr-1 h-3 w-3 animate-spin" />
                    <Sparkles v-else class="mr-1 h-3 w-3" />
                    {{ probingStrm ? '探测中...' : '探测 302 播放链' }}
                  </Button>
                  <Button size="sm" variant="outline" class="h-6 px-2 text-[11px]" @click="copyText(filePreview.strm_url, '已复制 STRM 原始播放地址')">
                    <Copy class="mr-1 h-3 w-3" />
                    复制原始 URL
                  </Button>
                </div>
              </div>
              <div
                v-if="strmProbeResult"
                class="rounded-lg border px-2.5 py-1.5 text-[11px]"
                :class="
                  strmProbeResult.ok
                    ? 'border-emerald-500/35 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300'
                    : 'border-rose-500/35 bg-rose-500/10 text-rose-700 dark:text-rose-300'
                "
              >
                <span class="font-semibold">{{ strmProbeResult.ok ? '✅ 播放链通过' : '❌ 播放链异常' }}</span>
                · 模式 {{ strmProbeResult.stage3_resolve?.effective_transport || '—' }}
                · 解析 {{ strmProbeResult.stage3_resolve?.resolve_ms ?? '—' }} ms
                · 上游 HTTP {{ strmProbeResult.stage4_upstream?.http_status ?? 'ERR' }}
                <span v-if="strmProbeResult.stage3_resolve?.error || strmProbeResult.stage4_upstream?.error">
                  （{{ strmProbeResult.stage3_resolve?.error || strmProbeResult.stage4_upstream?.error }}）
                </span>
              </div>
              <div class="break-all rounded bg-[hsl(var(--background))] px-2.5 py-1.5 font-mono text-[11px]">
                {{ filePreview.strm_url || '(空文件)' }}
              </div>
              <div v-if="filePreview.decoded_url && filePreview.decoded_url !== filePreview.strm_url" class="space-y-1">
                <div class="text-[11px] text-[hsl(var(--muted-foreground))]">URL 解码路径（便于核对中文片名与层级）</div>
                <div class="break-all rounded bg-[hsl(var(--background))] px-2.5 py-1.5 font-mono text-[11px] text-emerald-700 dark:text-emerald-300">
                  {{ filePreview.decoded_url }}
                </div>
              </div>
              <div v-if="filePreview.sync_state === 'pending_update' && filePreview.planned_url" class="space-y-1 border-t border-[hsl(var(--border))] pt-2">
                <div class="text-[11px] font-medium text-amber-600 dark:text-amber-400">按当前缓存与配置预期生成的新地址</div>
                <div class="break-all rounded bg-amber-500/10 px-2.5 py-1.5 font-mono text-[11px] text-amber-800 dark:text-amber-200">
                  {{ filePreview.planned_url }}
                </div>
              </div>
            </div>

            <!-- 非 .strm 文本文件原文 -->
            <pre
              v-else
              class="max-h-72 overflow-auto rounded-lg bg-[hsl(var(--muted)/0.45)] p-3 font-mono text-[11px] leading-relaxed whitespace-pre-wrap break-all"
            >{{ filePreview.content }}</pre>
            <div v-if="filePreview.truncated" class="text-[11px] text-amber-600 dark:text-amber-400">
              文件大于 64 KB，已截断展示前部内容。
            </div>

            <!-- 同目录伴随侧车文件 -->
            <div v-if="filePreview.siblings.length > 1" class="space-y-1.5">
              <div class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">
                同目录伴随文件（{{ filePreview.siblings.length }}）
              </div>
              <div class="flex flex-wrap gap-1.5">
                <button
                  v-for="sib in filePreview.siblings"
                  :key="sib.rel_path"
                  type="button"
                  class="inline-flex items-center gap-1 rounded-lg border px-2 py-1 text-[11px] transition"
                  :class="
                    sib.is_current
                      ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.12)] font-semibold text-[hsl(var(--foreground))]'
                      : sib.previewable
                        ? 'border-[hsl(var(--border))] hover:bg-[hsl(var(--muted))] cursor-pointer'
                        : 'border-[hsl(var(--border)/0.6)] opacity-65 cursor-default'
                  "
                  :disabled="!sib.previewable || sib.is_current"
                  @click="openSiblingFile(sib.rel_path)"
                >
                  <span>{{ sib.name }}</span>
                  <span v-if="sib.size !== null" class="text-[10px] opacity-70">{{ formatBytes(sib.size) }}</span>
                </button>
              </div>
            </div>
          </template>
        </div>

        <!-- 缓存预期预览中「尚未落盘」的 .strm 详情面板 -->
        <div
          v-if="plannedInlinePreview"
          class="rounded-xl border border-sky-500/35 bg-sky-500/5 p-3.5 space-y-2 text-xs"
        >
          <div class="flex items-start justify-between gap-2">
            <div>
              <div class="font-semibold text-[hsl(var(--foreground))]">
                待生成 STRM 预览（Dry-Run）：{{ plannedInlinePreview.name }}
              </div>
              <div class="mt-0.5 font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
                目标相对路径：{{ plannedInlinePreview.rel_path }}
              </div>
            </div>
            <Button size="sm" variant="ghost" class="h-7 px-2" @click="plannedInlinePreview = null">
              <X class="h-3.5 w-3.5" />
            </Button>
          </div>
          <div class="space-y-1">
            <div class="flex items-center justify-between">
              <span class="text-[11px] text-[hsl(var(--muted-foreground))]">预期写入播放地址</span>
              <Button size="sm" variant="outline" class="h-6 px-2 text-[11px]" @click="copyText(plannedInlinePreview.planned_url, '已复制预期 URL')">
                <Copy class="mr-1 h-3 w-3" />
                复制 URL
              </Button>
            </div>
            <div class="break-all rounded bg-[hsl(var(--background))] px-2.5 py-1.5 font-mono text-[11px]">
              {{ plannedInlinePreview.planned_url }}
            </div>
          </div>
          <div v-if="plannedInlinePreview.decoded_url && plannedInlinePreview.decoded_url !== plannedInlinePreview.planned_url" class="space-y-1">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">URL 解码路径</div>
            <div class="break-all rounded bg-[hsl(var(--background))] px-2.5 py-1.5 font-mono text-[11px] text-emerald-700 dark:text-emerald-300">
              {{ plannedInlinePreview.decoded_url }}
            </div>
          </div>
        </div>
      </div>
    </SettingCard>
  </div>
</template>
