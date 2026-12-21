<script setup lang="ts">
import { driveTypeLabel } from '@/utils/driveType'
import BaseModal from '@/components/ui/BaseModal.vue'
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import axios from 'axios'
import { Database, RefreshCw, ShieldCheck, Trash2, AlertTriangle, Loader2, X, Link2 } from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SettingCard } from '@/components/ui/setting-card'
import { http } from '@/api/http'
import { useToast } from '@/composables/useToast'
import { formatBytes } from '@/lib/capacity'
import { copyText } from '@/lib/clipboard'
import { extractErrorMessage } from '@/lib/driveAuth'

interface CasReplicaAccountSummary {
  account_id: number
  account_name: string
  drive_type: string
  count: number
  total_bytes: number
}

interface CasAssetSummary {
  total_manifests: number
  multi_source_count: number
  single_source_count: number
  orphan_count: number
  remote_orphan_count?: number
  remote_orphan_bytes?: number
  coverage_ratio: number
  by_drive: Record<string, number>
  replica_by_drive: Record<string, number>
  replica_accounts?: CasReplicaAccountSummary[]
}

interface CasSourceBadge {
  drive_type: string
  account_id: number
  account_name?: string
  is_replica: boolean
  active: boolean
}

interface CasAssetItem {
  store_rel_path: string
  rel_path: string
  name: string
  size: number
  source_count: number
  active_source_count: number
  origin_drive: string
  drives: string[]
  inactive_drives?: string[]
  source_badges?: CasSourceBadge[]
  replica_drives: string[]
  is_orphan: boolean
  orphan_reason: string
  updated_at: string | null
}

interface CasRemoteCandidate {
  replica_id: number
  origin_account_id: number
  replica_account_id: number
  replica_drive_type: string
  replica_fid: string
  replica_path: string
  file_size: number
  state: string
  reason: string
}

interface CasRemoteBlocked {
  replica_id: number
  account_id: number
  drive_type: string
  replica_path: string
  reason: string
}

interface CasCleanupResult {
  ok?: boolean
  dry_run?: boolean
  include_remote_replicas?: boolean
  orphan_count?: number
  deleted?: number
  paths?: string[]
  remote_candidate_count?: number
  remote_reclaimable_bytes?: number
  remote_candidates?: CasRemoteCandidate[]
  remote_deleted?: number
  remote_reclaimed_bytes?: number
  remote_blocked?: CasRemoteBlocked[]
  remote_errors?: string[]
  message?: string
}

interface CasActiveOpResult {
  ok?: boolean
  dry_run?: boolean
  store_rel_path?: string
  rel_path?: string
  name?: string
  account_id?: number
  account_name?: string
  drive_type?: string
  delete_remote_replicas?: boolean
  deleted_manifest?: boolean
  requested_count?: number
  deleted_manifests?: number
  manifests_to_update?: number
  manifests_to_remove?: number
  manifests_updated?: number
  manifests_removed?: number
  replica_records_count?: number
  replicas_marked_deleted?: number
  paths?: string[]
  remote_candidate_count?: number
  remote_reclaimable_bytes?: number
  remote_candidates?: CasRemoteCandidate[]
  remote_deleted?: number
  remote_reclaimed_bytes?: number
  remote_blocked?: CasRemoteBlocked[]
  remote_errors?: string[]
  message?: string
}

const props = defineProps<{ canWrite: boolean }>()
const { toast } = useToast()

const loading = ref(false)
const cleaning = ref(false)
const previewingCleanup = ref(false)
const cleanupModalOpen = ref(false)
const includeRemoteReplicas = ref(false)
const cleanupPreview = ref<CasCleanupResult | null>(null)
const filterMode = ref<'all' | 'multi' | 'single' | 'orphan'>('all')
const query = ref('')
const summary = ref<CasAssetSummary | null>(null)
const items = ref<CasAssetItem[]>([])
const selectedPaths = ref<string[]>([])

// WP-3B / v3.2.1: 单条删除、多选批量删除 & 按目标备盘一键移除（居中毛玻璃弹窗预演 -> 二次确认）
const activeModalMode = ref<'none' | 'single' | 'batch' | 'account'>('none')
const activeTargetItem = ref<CasAssetItem | null>(null)
const activeBatchPaths = ref<string[]>([])
const activeTargetAccountId = ref<number | null>(null)
const activeDeleteRemote = ref(false)
const activePreviewing = ref(false)
const activeExecuting = ref(false)
const activePreview = ref<CasActiveOpResult | null>(null)

const allCurrentSelected = computed(
  () => items.value.length > 0 && items.value.every((it) => selectedPaths.value.includes(it.store_rel_path)),
)

function toggleSelectAll() {
  if (allCurrentSelected.value) {
    selectedPaths.value = []
  } else {
    selectedPaths.value = items.value.map((it) => it.store_rel_path)
  }
}

function toggleSelectOne(path: string) {
  const idx = selectedPaths.value.indexOf(path)
  if (idx >= 0) selectedPaths.value.splice(idx, 1)
  else selectedPaths.value.push(path)
}

const copyingPath = ref<string | null>(null)

async function handleCopyCasPlayUrl(item: CasAssetItem) {
  if (copyingPath.value !== null) return
  copyingPath.value = item.store_rel_path
  try {
    const { data } = await http.post<{ url: string }>(
      '/dl302/cas/assets/playback-url',
      { store_rel_path: item.store_rel_path },
      { headers: { 'X-Silent-Toast': '1' } },
    )
    if (isUnmounted) return
    const url = new URL(data.url, window.location.origin)
    if (url.origin !== window.location.origin || !url.pathname.startsWith('/dl2/cas/') || !url.searchParams.get('token')) {
      toast.error('未取得播放授权，请稍后重试')
      return
    }
    const ok = await copyText(url.href, { sensitive: true })
    if (ok) toast.success('已复制授权播放链接，可直接粘贴到 VLC / IINA / PotPlayer 测试播放')
    else toast.error('复制失败，请检查浏览器剪贴板权限')
  } catch (err) {
    if (isUnmounted || isRequestCanceled(err)) return
    const response = (err as { response?: { status?: number; data?: { code?: string } } })?.response
    if (response?.data?.code === 'DL2_DISABLED') toast.error('直链播放已关闭，请先开启直链播放')
    else if (response?.data?.code === 'DL302_CAS_ASSET_PARAM_INVALID') toast.error('未找到可播放的文件，请刷新后重试')
    else if (response?.status === 403) toast.error('没有复制播放链接的权限')
    else toast.error('未取得播放授权，请检查播放设置或稍后重试')
  } finally {
    copyingPath.value = null
  }
}

let loadReqSeq = 0
let loadAbortController: AbortController | null = null
let cleanupReqSeq = 0
let cleanupAbortController: AbortController | null = null
let activeOpReqSeq = 0
let activeOpAbortController: AbortController | null = null
let isUnmounted = false

function isRequestCanceled(err: unknown): boolean {
  if (axios.isCancel(err)) return true
  const e = err as { code?: string; name?: string } | null
  return e?.code === 'ERR_CANCELED' || e?.name === 'AbortError' || e?.name === 'CanceledError'
}

const coveragePct = computed(() => {
  const ratio = Number(summary.value?.coverage_ratio || 0)
  return `${(ratio * 100).toFixed(1)}%`
})

const totalOrphanCount = computed(
  () => (summary.value?.orphan_count || 0) + (summary.value?.remote_orphan_count || 0),
)

const canConfirmCleanup = computed(
  () =>
    !cleaning.value &&
    !previewingCleanup.value &&
    cleanupPreview.value !== null &&
    Boolean(cleanupPreview.value.include_remote_replicas) === includeRemoteReplicas.value,
)

const replicaDriveEntries = computed(() =>
  Object.entries(summary.value?.replica_by_drive || {}).sort((a, b) => b[1] - a[1]),
)

const replicaAccounts = computed(() => summary.value?.replica_accounts || [])

const canConfirmActiveOp = computed(() => {
  if (activeExecuting.value || activePreviewing.value || !activePreview.value) return false
  if (Boolean(activePreview.value.delete_remote_replicas) !== activeDeleteRemote.value) return false
  if (activeModalMode.value === 'single') {
    return Boolean(activeTargetItem.value && activePreview.value.store_rel_path === activeTargetItem.value.store_rel_path)
  }
  if (activeModalMode.value === 'batch') {
    return activeBatchPaths.value.length > 0 && Number(activePreview.value.requested_count || 0) === activeBatchPaths.value.length
  }
  if (activeModalMode.value === 'account') {
    return Boolean(activeTargetAccountId.value && activePreview.value.account_id === activeTargetAccountId.value)
  }
  return false
})

async function runActiveOpPreview() {
  if (!props.canWrite || activeModalMode.value === 'none') return
  const seq = ++activeOpReqSeq
  activeOpAbortController?.abort()
  const controller = new AbortController()
  activeOpAbortController = controller
  activePreview.value = null
  activePreviewing.value = true
  try {
    const endpoint =
      activeModalMode.value === 'single'
        ? '/dl302/cas/assets/delete'
        : activeModalMode.value === 'batch'
          ? '/dl302/cas/assets/batch-delete'
          : '/dl302/cas/assets/remove-account'
    const body =
      activeModalMode.value === 'single'
        ? {
            store_rel_path: activeTargetItem.value?.store_rel_path || '',
            delete_remote_replicas: activeDeleteRemote.value,
            dry_run: true,
          }
        : activeModalMode.value === 'batch'
          ? {
              store_rel_paths: [...activeBatchPaths.value],
              delete_remote_replicas: activeDeleteRemote.value,
              dry_run: true,
            }
          : {
              account_id: Number(activeTargetAccountId.value || 0),
              delete_remote_replicas: activeDeleteRemote.value,
              dry_run: true,
            }
    const { data } = await http.post<CasActiveOpResult>(endpoint, body, { signal: controller.signal })
    if (isUnmounted || seq !== activeOpReqSeq) return
    activePreview.value = data
  } catch (err) {
    if (isRequestCanceled(err) || isUnmounted || seq !== activeOpReqSeq) return
    toast.error(extractErrorMessage(err, '预演 CAS 删除操作失败'))
  } finally {
    if (!isUnmounted && seq === activeOpReqSeq) {
      activePreviewing.value = false
      if (activeOpAbortController === controller) activeOpAbortController = null
    }
  }
}

function handleOpenSingleDeleteModal(item: CasAssetItem) {
  if (!props.canWrite || activeExecuting.value) return
  activeTargetItem.value = item
  activeBatchPaths.value = []
  activeTargetAccountId.value = null
  activeDeleteRemote.value = false
  activePreview.value = null
  activeModalMode.value = 'single'
  void runActiveOpPreview()
}

function handleOpenBatchDeleteModal() {
  if (!props.canWrite || activeExecuting.value || !selectedPaths.value.length) return
  activeTargetItem.value = null
  activeBatchPaths.value = [...selectedPaths.value]
  activeTargetAccountId.value = null
  activeDeleteRemote.value = false
  activePreview.value = null
  activeModalMode.value = 'batch'
  void runActiveOpPreview()
}

function handleOpenRemoveAccountModal() {
  if (!props.canWrite || activeExecuting.value || !replicaAccounts.value.length) return
  activeTargetItem.value = null
  activeBatchPaths.value = []
  activeTargetAccountId.value = replicaAccounts.value[0]?.account_id ?? null
  activeDeleteRemote.value = false
  activePreview.value = null
  activeModalMode.value = 'account'
  void runActiveOpPreview()
}

function handleCloseActiveModal() {
  if (activeExecuting.value) return
  activeOpAbortController?.abort()
  activeOpAbortController = null
  activeModalMode.value = 'none'
  activePreview.value = null
}

async function handleConfirmActiveOp() {
  if (!props.canWrite || !canConfirmActiveOp.value) return
  const seq = ++activeOpReqSeq
  activeOpAbortController?.abort()
  const controller = new AbortController()
  activeOpAbortController = controller
  activeExecuting.value = true
  try {
    const endpoint =
      activeModalMode.value === 'single'
        ? '/dl302/cas/assets/delete'
        : activeModalMode.value === 'batch'
          ? '/dl302/cas/assets/batch-delete'
          : '/dl302/cas/assets/remove-account'
    const body =
      activeModalMode.value === 'single'
        ? {
            store_rel_path: activeTargetItem.value?.store_rel_path || '',
            delete_remote_replicas: activeDeleteRemote.value,
            dry_run: false,
          }
        : activeModalMode.value === 'batch'
          ? {
              store_rel_paths: [...activeBatchPaths.value],
              delete_remote_replicas: activeDeleteRemote.value,
              dry_run: false,
            }
          : {
              account_id: Number(activeTargetAccountId.value || 0),
              delete_remote_replicas: activeDeleteRemote.value,
              dry_run: false,
            }
    const { data } = await http.post<CasActiveOpResult>(endpoint, body, { signal: controller.signal })
    if (isUnmounted || seq !== activeOpReqSeq) return
    const remoteErrors = data.remote_errors || []
    if (remoteErrors.length > 0) {
      toast.error(`${data.message || '操作已完成'}（${remoteErrors.length} 个远端副本失败：${remoteErrors[0]}）`)
    } else {
      toast.success(data.message || '已移除 CAS 资产记录')
    }
    if (activeModalMode.value === 'batch') {
      selectedPaths.value = []
    }
    activeModalMode.value = 'none'
    activePreview.value = null
    await loadAssets()
  } catch (err) {
    if (isRequestCanceled(err) || isUnmounted || seq !== activeOpReqSeq) return
    toast.error(extractErrorMessage(err, '执行 CAS 删除操作失败'))
  } finally {
    if (!isUnmounted && seq === activeOpReqSeq) {
      activeExecuting.value = false
      if (activeOpAbortController === controller) activeOpAbortController = null
    }
  }
}

async function loadAssets() {
  const seq = ++loadReqSeq
  loadAbortController?.abort()
  const controller = new AbortController()
  loadAbortController = controller
  loading.value = true
  try {
    const { data } = await http.get<{ summary: CasAssetSummary; items: CasAssetItem[] }>('/dl302/cas/assets', {
      params: { filter_mode: filterMode.value, q: query.value.trim() || undefined, limit: 80 },
      signal: controller.signal,
    })
    if (isUnmounted || seq !== loadReqSeq) return
    summary.value = data.summary
    items.value = data.items || []
    const validSet = new Set(items.value.map((it) => it.store_rel_path))
    selectedPaths.value = selectedPaths.value.filter((p) => validSet.has(p))
  } catch (err) {
    if (isRequestCanceled(err) || isUnmounted || seq !== loadReqSeq) return
    toast.error(extractErrorMessage(err, '加载 CAS 灾备资产失败'))
  } finally {
    if (!isUnmounted && seq === loadReqSeq) {
      loading.value = false
      if (loadAbortController === controller) {
        loadAbortController = null
      }
    }
  }
}

async function runCleanupPreview() {
  if (!props.canWrite) return
  const seq = ++cleanupReqSeq
  cleanupAbortController?.abort()
  const controller = new AbortController()
  cleanupAbortController = controller
  cleanupPreview.value = null
  previewingCleanup.value = true
  try {
    const { data } = await http.post<CasCleanupResult>(
      '/dl302/cas/assets/cleanup',
      {
        dry_run: true,
        include_remote_replicas: includeRemoteReplicas.value,
      },
      { signal: controller.signal },
    )
    if (isUnmounted || seq !== cleanupReqSeq) return
    cleanupPreview.value = data
  } catch (err) {
    if (isRequestCanceled(err) || isUnmounted || seq !== cleanupReqSeq) return
    toast.error(extractErrorMessage(err, '预览孤儿 CAS 清单失败'))
  } finally {
    if (!isUnmounted && seq === cleanupReqSeq) {
      previewingCleanup.value = false
      if (cleanupAbortController === controller) {
        cleanupAbortController = null
      }
    }
  }
}

function handleOpenCleanupModal() {
  if (!props.canWrite || cleaning.value) return
  const localCount = summary.value?.orphan_count || 0
  const remoteCount = summary.value?.remote_orphan_count || 0
  if (localCount + remoteCount <= 0) return
  includeRemoteReplicas.value = localCount === 0 && remoteCount > 0
  cleanupPreview.value = null
  cleanupModalOpen.value = true
  void runCleanupPreview()
}

function handleCloseCleanupModal() {
  if (cleaning.value) return
  cleanupAbortController?.abort()
  cleanupAbortController = null
  cleanupModalOpen.value = false
}

async function handleCleanupOrphans() {
  if (!props.canWrite || !canConfirmCleanup.value) return
  const seq = ++cleanupReqSeq
  cleanupAbortController?.abort()
  const controller = new AbortController()
  cleanupAbortController = controller
  cleaning.value = true
  try {
    const { data } = await http.post<CasCleanupResult>(
      '/dl302/cas/assets/cleanup',
      {
        dry_run: false,
        include_remote_replicas: includeRemoteReplicas.value,
      },
      { signal: controller.signal },
    )
    if (isUnmounted || seq !== cleanupReqSeq) return
    const remoteErrors = data.remote_errors || []
    if (remoteErrors.length > 0) {
      const baseMsg = data.message || `已清理 ${data.deleted || 0} 份本地清单 / ${data.remote_deleted || 0} 个远端副本`
      toast.error(`${baseMsg}（${remoteErrors.length} 个远端副本清理失败：${remoteErrors[0]}）`)
    } else {
      toast.success(data.message || `已清理 ${data.deleted || 0} 份孤儿清单`)
    }
    cleanupModalOpen.value = false
    await loadAssets()
  } catch (err) {
    if (isRequestCanceled(err) || isUnmounted || seq !== cleanupReqSeq) return
    toast.error(extractErrorMessage(err, '清理孤儿 CAS 清单失败'))
  } finally {
    if (!isUnmounted && seq === cleanupReqSeq) {
      cleaning.value = false
      if (cleanupAbortController === controller) {
        cleanupAbortController = null
      }
    }
  }
}

onMounted(() => {
  void loadAssets()
})

onBeforeUnmount(() => {
  isUnmounted = true
  loadAbortController?.abort()
  loadAbortController = null
  cleanupAbortController?.abort()
  cleanupAbortController = null
  activeOpAbortController?.abort()
  activeOpAbortController = null
})
</script>

<template>
  <SettingCard
    title="CAS 多源灾备资产与覆盖率看板"
    description="查看各网盘的备用副本和失联文件。主盘异常时，已有播放链接也能自动切换到备用网盘。"
    :icon="ShieldCheck"
  >
    <template #actions>
      <div class="flex flex-wrap items-center gap-1.5">
        <Button variant="outline" size="sm" class="h-7 px-2.5 text-xs" :disabled="loading" @click="loadAssets">
          <RefreshCw class="mr-1 h-3.5 w-3.5" :class="{ 'animate-spin': loading }" />
          刷新
        </Button>
        <Button
          v-if="canWrite && selectedPaths.length > 0"
          variant="outline"
          size="sm"
          class="h-7 px-2.5 text-xs text-rose-600 hover:bg-rose-500/10 dark:text-rose-400"
          :disabled="activeExecuting"
          @click="handleOpenBatchDeleteModal"
        >
          <Trash2 class="mr-1 h-3.5 w-3.5" />
          批量删除已选（{{ selectedPaths.length }} 条）
        </Button>
        <Button
          v-if="canWrite && replicaAccounts.length > 0"
          variant="outline"
          size="sm"
          class="h-7 px-2.5 text-xs text-amber-700 hover:bg-amber-500/10 dark:text-amber-300"
          :disabled="activeExecuting"
          @click="handleOpenRemoveAccountModal"
        >
          <Database class="mr-1 h-3.5 w-3.5" />
          按备盘移除
        </Button>
        <Button
          v-if="canWrite && totalOrphanCount > 0"
          variant="outline"
          size="sm"
          class="h-7 px-2.5 text-xs text-rose-600 hover:bg-rose-500/10 dark:text-rose-400"
          :disabled="cleaning"
          @click="handleOpenCleanupModal"
        >
          <Loader2 v-if="cleaning" class="mr-1 h-3.5 w-3.5 animate-spin" />
          <Trash2 v-else class="mr-1 h-3.5 w-3.5" />
          清理孤儿 ({{ totalOrphanCount }})
        </Button>
      </div>
    </template>

    <div class="space-y-3 text-xs">
      <!-- KPI 摘要 -->
      <div class="grid grid-cols-2 gap-2 sm:grid-cols-4">
        <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">总 CAS 清单</div>
          <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
            {{ summary?.total_manifests ?? 0 }}
          </div>
        </div>
        <div class="rounded-xl border border-emerald-500/30 bg-emerald-500/8 px-3 py-2">
          <div class="text-[11px] text-emerald-700 dark:text-emerald-300">多源灾备覆盖率</div>
          <div class="mt-0.5 font-mono text-sm font-semibold text-emerald-700 dark:text-emerald-300">
            {{ coveragePct }}（{{ summary?.multi_source_count ?? 0 }} 份）
          </div>
        </div>
        <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">单源清单</div>
          <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
            {{ summary?.single_source_count ?? 0 }}
          </div>
        </div>
        <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">孤儿清单 / 远端孤儿</div>
          <div
            class="mt-0.5 font-mono text-sm font-semibold"
            :class="totalOrphanCount > 0 ? 'text-amber-600 dark:text-amber-400' : 'text-[hsl(var(--foreground))]'"
          >
            {{ summary?.orphan_count ?? 0 }}
            <span v-if="(summary?.remote_orphan_count || 0) > 0" class="text-xs font-normal text-amber-600 dark:text-amber-400">
              / 远端 {{ summary?.remote_orphan_count }}
            </span>
          </div>
        </div>
      </div>

      <!-- 各盘秒传副本分布 -->
      <div v-if="replicaDriveEntries.length" class="flex flex-wrap items-center gap-1.5 text-[11px]">
        <span class="text-[hsl(var(--muted-foreground))]">跨盘秒传备源分布：</span>
        <span
          v-for="[drv, cnt] in replicaDriveEntries"
          :key="drv"
          class="inline-flex items-center gap-1 rounded-full border border-emerald-500/30 bg-emerald-500/10 px-2 py-0.5 font-medium text-emerald-700 dark:text-emerald-300"
        >
          <Database class="h-3 w-3" />
          {{ driveTypeLabel(drv) }} · {{ cnt }}
        </span>
      </div>

      <!-- 筛选条 -->
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex flex-wrap items-center gap-1">
          <button
            v-for="tab in [
              { k: 'all', l: '全部' },
              { k: 'multi', l: '多源灾备' },
              { k: 'single', l: '单源待补' },
              { k: 'orphan', l: '孤儿清单' },
            ]"
            :key="tab.k"
            type="button"
            class="rounded-lg px-2.5 py-1 text-[11px] font-medium transition cursor-pointer"
            :class="
              filterMode === tab.k
                ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]'
                : 'bg-[hsl(var(--muted)/0.45)] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
            "
            @click="filterMode = tab.k as any; loadAssets()"
          >
            {{ tab.l }}
          </button>
        </div>
        <div class="flex items-center gap-1.5">
          <Input
            v-model="query"
            placeholder="按片名/路径筛选..."
            class="h-8 w-44 text-xs sm:w-56"
            @keydown.enter="loadAssets"
          />
          <Button size="sm" variant="outline" class="h-8 text-xs" @click="loadAssets">搜索</Button>
        </div>
      </div>

      <!-- 明细列表 -->
      <div v-if="loading && !items.length" class="space-y-1.5">
        <div v-for="i in 3" :key="i" class="h-9 animate-pulse rounded-lg bg-[hsl(var(--muted)/0.55)]" />
      </div>
      <div
        v-else-if="!items.length"
        class="rounded-xl border border-dashed border-[hsl(var(--border))] py-8 text-center text-[11.5px] text-[hsl(var(--muted-foreground))]"
      >
        当前筛选下暂无 CAS 清单；在下方对任意网盘触发「生成 CAS 数据」或开启自动化增量即可积累多源灾备。
      </div>
      <div v-else class="max-h-64 overflow-auto rounded-xl border border-[hsl(var(--border))]">
        <table class="w-full min-w-[680px] text-left text-[11.5px]">
          <thead class="sticky top-0 bg-[hsl(var(--muted)/0.7)] text-[hsl(var(--muted-foreground))] backdrop-blur-sm">
            <tr>
              <th v-if="canWrite" class="w-9 px-2.5 py-2 text-center">
                <input
                  type="checkbox"
                  :checked="allCurrentSelected"
                  aria-label="全选当前列表"
                  class="rounded border-[hsl(var(--border))] cursor-pointer"
                  @change="toggleSelectAll"
                />
              </th>
              <th class="px-3 py-2 font-medium">影片 / 相对路径</th>
              <th class="px-3 py-2 font-medium">体积</th>
              <th class="px-3 py-2 font-medium">可用源 / 秒传备盘</th>
              <th class="px-3 py-2 font-medium">状态</th>
              <th class="px-3 py-2 text-right font-medium">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-[hsl(var(--border)/0.7)]">
            <tr v-for="item in items" :key="item.store_rel_path" class="hover:bg-[hsl(var(--muted)/0.25)]">
              <td v-if="canWrite" class="w-9 px-2.5 py-2 text-center">
                <input
                  type="checkbox"
                  :checked="selectedPaths.includes(item.store_rel_path)"
                  :aria-label="`选择 ${item.name}`"
                  class="rounded border-[hsl(var(--border))] cursor-pointer"
                  @change="toggleSelectOne(item.store_rel_path)"
                />
              </td>
              <td class="max-w-[260px] px-3 py-2">
                <div class="truncate font-medium text-[hsl(var(--foreground))]" :title="item.name">{{ item.name }}</div>
                <div class="truncate font-mono text-[10px] text-[hsl(var(--muted-foreground))]" :title="item.rel_path">{{ item.rel_path }}</div>
              </td>
              <td class="whitespace-nowrap px-3 py-2 font-mono text-[hsl(var(--muted-foreground))]">
                {{ item.size > 0 ? formatBytes(item.size) : '—' }}
              </td>
              <td class="px-3 py-2">
                <div class="flex flex-wrap gap-1">
                  <template v-if="item.source_badges && item.source_badges.length">
                    <span
                      v-for="(sb, idx) in item.source_badges"
                      :key="`${sb.drive_type}-${sb.account_id}-${idx}`"
                      class="rounded px-1.5 py-0.5 text-[10px] font-medium"
                      :class="
                        !sb.active
                          ? 'bg-[hsl(var(--muted)/0.55)] text-[hsl(var(--muted-foreground))] line-through opacity-75'
                          : sb.is_replica
                            ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                            : 'bg-[hsl(var(--muted))] text-[hsl(var(--foreground))]'
                      "
                      :title="
                        !sb.active
                          ? '该源所属网盘账号已停用或已删除，不计入有效可用源数量'
                          : sb.account_name
                            ? `${sb.account_name}（${driveTypeLabel(sb.drive_type)}）`
                            : driveTypeLabel(sb.drive_type)
                      "
                    >
                      {{ driveTypeLabel(sb.drive_type) }}{{ !sb.active ? '（已停用）' : sb.is_replica ? '（备）' : '' }}
                    </span>
                  </template>
                  <template v-else>
                    <span
                      v-for="drv in item.drives"
                      :key="drv"
                      class="rounded px-1.5 py-0.5 text-[10px] font-medium"
                      :class="
                        (item.inactive_drives || []).includes(drv)
                          ? 'bg-[hsl(var(--muted)/0.55)] text-[hsl(var(--muted-foreground))] line-through opacity-75'
                          : item.replica_drives.includes(drv)
                            ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                            : 'bg-[hsl(var(--muted))] text-[hsl(var(--foreground))]'
                      "
                      :title="(item.inactive_drives || []).includes(drv) ? '该源所属网盘账号已停用或已删除，不计入有效可用源数量' : driveTypeLabel(drv)"
                    >
                      {{ driveTypeLabel(drv) }}{{ (item.inactive_drives || []).includes(drv) ? '（已停用）' : item.replica_drives.includes(drv) ? '（备）' : '' }}
                    </span>
                  </template>
                </div>
              </td>
              <td class="whitespace-nowrap px-3 py-2">
                <span
                  v-if="item.is_orphan"
                  class="inline-flex items-center gap-1 rounded-full bg-rose-500/15 px-2 py-0.5 text-[10px] font-medium text-rose-600 dark:text-rose-400"
                >
                  <AlertTriangle class="h-3 w-3" />
                  {{ item.orphan_reason || '孤儿' }}
                </span>
                <span
                  v-else-if="item.active_source_count >= 2"
                  class="rounded-full bg-emerald-500/15 px-2 py-0.5 text-[10px] font-medium text-emerald-700 dark:text-emerald-300"
                >
                  {{ item.active_source_count }} 源灾备
                </span>
                <span
                  v-else
                  class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[10px] font-medium text-amber-700 dark:text-amber-300"
                  :title="
                    (item.inactive_drives?.length || 0) > 0
                      ? '仅统计当前已启用的有效网盘源；已停用/已删除账号源不计入容灾副本'
                      : '当前仅有 1 个有效网盘源'
                  "
                >
                  单源
                </span>
              </td>
              <td class="whitespace-nowrap px-3 py-2 text-right">
                <div class="inline-flex items-center gap-1">
                  <button
                    type="button"
                    class="inline-flex items-center gap-1 rounded-md px-2 py-1 text-[11px] font-medium text-[hsl(var(--primary))] transition hover:bg-[hsl(var(--primary)/0.1)] cursor-pointer"
                    title="复制授权播放链接，可粘贴到 VLC / IINA / PotPlayer 测试播放"
                    :disabled="copyingPath !== null"
                    @click="handleCopyCasPlayUrl(item)"
                  >
                    <Loader2 v-if="copyingPath === item.store_rel_path" class="h-3 w-3 animate-spin" />
                    <Link2 v-else class="h-3 w-3" />
                    复制播放链
                  </button>
                  <button
                    v-if="canWrite"
                    type="button"
                    class="inline-flex items-center gap-1 rounded-md px-2 py-1 text-[11px] font-medium text-rose-600 transition hover:bg-rose-500/10 dark:text-rose-400 cursor-pointer"
                    :disabled="activeExecuting"
                    @click="handleOpenSingleDeleteModal(item)"
                  >
                    <Trash2 class="h-3 w-3" />
                    删除
                  </button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <BaseModal
      :open="cleanupModalOpen"
      hide-header
      width="max-w-xl"
      z-class="z-[85]"
      @close="handleCloseCleanupModal"
    >
          <div class="flex items-center justify-between border-b border-[hsl(var(--border))] px-5 py-4">
            <h3 class="text-base font-semibold text-[hsl(var(--foreground))]">
              清理孤儿 CAS 清单与副本预览
            </h3>
            <button
              type="button"
              class="rounded-md p-1 transition-colors hover:bg-[hsl(var(--muted))]"
              :disabled="cleaning"
              @click="handleCloseCleanupModal"
            >
              <X class="h-4 w-4 text-[hsl(var(--muted-foreground))]" />
            </button>
          </div>

          <div class="flex-1 space-y-3 overflow-y-auto px-5 py-4 text-xs">
            <p class="leading-relaxed text-[hsl(var(--muted-foreground))]">
              默认仅清理本地 <code class="rounded bg-[hsl(var(--muted))] px-1">cas_store</code> 中所有源账号已删除/禁用或清单损坏的
              <code class="rounded bg-[hsl(var(--muted))] px-1">.cas</code> 描述文件。
            </p>

            <label class="flex items-start gap-2.5 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] px-3 py-2.5 cursor-pointer select-none">
              <input
                v-model="includeRemoteReplicas"
                type="checkbox"
                class="mt-0.5 rounded border-[hsl(var(--border))]"
                :disabled="cleaning || previewingCleanup"
                @change="runCleanupPreview"
              />
              <span class="space-y-0.5">
                <span class="block font-medium text-[hsl(var(--foreground))]">
                  同步清理云盘 /cas/ 目录下已失联的孤儿副本
                </span>
                <span class="block text-[11px] text-[hsl(var(--muted-foreground))]">
                  仅清理严格位于托管灾备目录内且源视频已失联的副本；自动阻断迅雷/光鸭物理强删。
                </span>
              </span>
            </label>

            <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] p-3 space-y-1.5">
              <div v-if="previewingCleanup" class="flex items-center gap-2 text-[hsl(var(--muted-foreground))]">
                <Loader2 class="h-3.5 w-3.5 animate-spin" />
                正在执行预演...
              </div>
              <template v-else-if="cleanupPreview">
                <div class="font-medium text-[hsl(var(--foreground))]">
                  {{ cleanupPreview.message || `发现 ${cleanupPreview.orphan_count ?? 0} 份本地孤儿清单` }}
                </div>
                <div class="flex flex-wrap gap-3 text-[11px] text-[hsl(var(--muted-foreground))]">
                  <span>本地孤儿 .cas：<b>{{ cleanupPreview.orphan_count ?? 0 }}</b> 份</span>
                  <span v-if="includeRemoteReplicas">
                    远端待回收副本：<b>{{ cleanupPreview.remote_candidate_count ?? 0 }}</b> 个（{{ formatBytes(cleanupPreview.remote_reclaimable_bytes || 0) }}）
                  </span>
                  <span v-if="cleanupPreview.remote_blocked?.length" class="text-amber-600 dark:text-amber-400">
                    安全拦截：<b>{{ cleanupPreview.remote_blocked.length }}</b> 个
                  </span>
                </div>
                <div
                  v-if="cleanupPreview.paths?.length"
                  class="mt-1 max-h-36 overflow-auto rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--background))] p-2 font-mono text-[10.5px] text-[hsl(var(--muted-foreground))] space-y-0.5"
                >
                  <div v-for="p in cleanupPreview.paths" :key="p" class="truncate" :title="p">{{ p }}</div>
                </div>
                <div
                  v-if="cleanupPreview.remote_candidates?.length"
                  class="mt-1 max-h-32 overflow-auto rounded-lg border border-amber-500/30 bg-amber-500/5 p-2 font-mono text-[10.5px] text-amber-700 dark:text-amber-300 space-y-0.5"
                >
                  <div class="font-sans font-medium">待清理远端副本（/cas/）：</div>
                  <div
                    v-for="rc in cleanupPreview.remote_candidates"
                    :key="rc.replica_id"
                    class="flex items-center justify-between gap-2"
                    :title="rc.replica_path"
                  >
                    <span class="truncate">[{{ driveTypeLabel(rc.replica_drive_type) }}] {{ rc.replica_path }}</span>
                    <span class="shrink-0 text-[10px]">{{ formatBytes(rc.file_size || 0) }}</span>
                  </div>
                </div>
                <div
                  v-if="cleanupPreview.remote_blocked?.length"
                  class="mt-1 max-h-24 overflow-auto rounded-lg border border-rose-500/30 bg-rose-500/5 p-2 text-[10.5px] text-rose-700 dark:text-rose-300 space-y-0.5"
                >
                  <div class="font-medium">已自动阻断物理强删（需手动处理）：</div>
                  <div v-for="rb in cleanupPreview.remote_blocked" :key="rb.replica_id" class="truncate" :title="rb.reason">
                    [{{ driveTypeLabel(rb.drive_type) }}] {{ rb.replica_path }} — {{ rb.reason }}
                  </div>
                </div>
              </template>
            </div>
          </div>

          <div class="flex items-center justify-end gap-2 border-t border-[hsl(var(--border))] px-5 py-3">
            <Button variant="outline" size="sm" :disabled="cleaning" @click="handleCloseCleanupModal">取消</Button>
            <Button
              size="sm"
              class="bg-rose-600 text-white hover:bg-rose-700"
              :disabled="!canConfirmCleanup"
              @click="handleCleanupOrphans"
            >
              <Loader2 v-if="cleaning" class="mr-1 h-3.5 w-3.5 animate-spin" />
              <Trash2 v-else class="mr-1 h-3.5 w-3.5" />
              {{ cleaning ? '清理中...' : '确认清理' }}
            </Button>
          </div>
    </BaseModal>

    <!-- WP-3B / v3.2.1: 单条删除、多选批量删除 & 按目标备盘一键移除（居中毛玻璃弹窗预演 -> 二次确认） -->
    <BaseModal
      :open="activeModalMode !== 'none'"
      hide-header
      width="max-w-xl"
      z-class="z-[85]"
      @close="handleCloseActiveModal"
    >
          <div class="flex items-center justify-between border-b border-[hsl(var(--border))] px-5 py-4">
            <h3 class="text-base font-semibold text-[hsl(var(--foreground))]">
              {{
                activeModalMode === 'single'
                  ? '删除单条 CAS 资产预演'
                  : activeModalMode === 'batch'
                    ? `批量删除已选 CAS 资产预演（${activeBatchPaths.length} 条）`
                    : '按目标备盘移除 CAS 副本预演'
              }}
            </h3>
            <button
              type="button"
              class="rounded-md p-1 transition-colors hover:bg-[hsl(var(--muted))]"
              :disabled="activeExecuting"
              @click="handleCloseActiveModal"
            >
              <X class="h-4 w-4 text-[hsl(var(--muted-foreground))]" />
            </button>
          </div>

          <div class="flex-1 space-y-3 overflow-y-auto px-5 py-4 text-xs">
            <p class="leading-relaxed text-[hsl(var(--muted-foreground))]">
              <template v-if="activeModalMode === 'single'">
                仅移除本条本地 <code class="rounded bg-[hsl(var(--muted))] px-1">.cas</code> 清单与关联备源记录，<strong>绝不触碰主盘原视频文件</strong>。
              </template>
              <template v-else-if="activeModalMode === 'batch'">
                将批量移除已勾选的 <strong>{{ activeBatchPaths.length }}</strong> 条本地 <code class="rounded bg-[hsl(var(--muted))] px-1">.cas</code> 清单与关联备源记录，<strong>绝不触碰主盘原视频文件</strong>。
              </template>
              <template v-else>
                从全部命中本地 <code class="rounded bg-[hsl(var(--muted))] px-1">.cas</code> 清单中剥离所选备盘并记录排除标记（彻底杜绝后续播放触发自动补建副本复活），完整保留主盘原片与其他健康备盘。
              </template>
            </p>

            <div v-if="activeModalMode === 'single' && activeTargetItem" class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
              <div class="font-medium text-[hsl(var(--foreground))] truncate">{{ activeTargetItem.name }}</div>
              <div class="font-mono text-[10.5px] text-[hsl(var(--muted-foreground))] truncate">{{ activeTargetItem.rel_path }}</div>
            </div>

            <div v-if="activeModalMode === 'batch' && activeBatchPaths.length" class="max-h-28 overflow-auto rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] px-3 py-2 font-mono text-[10.5px] text-[hsl(var(--muted-foreground))] space-y-0.5">
              <div v-for="p in activeBatchPaths.slice(0, 20)" :key="p" class="truncate" :title="p">{{ p }}</div>
              <div v-if="activeBatchPaths.length > 20" class="font-sans text-[11px]">……及另外 {{ activeBatchPaths.length - 20 }} 条</div>
            </div>

            <div v-if="activeModalMode === 'account'" class="space-y-1.5">
              <label class="block text-[11px] font-medium text-[hsl(var(--foreground))]">选择待移除的目标备盘账号</label>
              <select
                v-model.number="activeTargetAccountId"
                class="h-9 w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 text-xs text-[hsl(var(--foreground))]"
                :disabled="activeExecuting || activePreviewing"
                @change="runActiveOpPreview"
              >
                <option v-for="acc in replicaAccounts" :key="acc.account_id" :value="acc.account_id">
                  {{ acc.account_name }} [{{ driveTypeLabel(acc.drive_type) }}] — {{ acc.count }} 份副本（{{ formatBytes(acc.total_bytes || 0) }}）
                </option>
              </select>
            </div>

            <label class="flex items-start gap-2.5 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] px-3 py-2.5 cursor-pointer select-none">
              <input
                v-model="activeDeleteRemote"
                type="checkbox"
                class="mt-0.5 rounded border-[hsl(var(--border))]"
                :disabled="activeExecuting || activePreviewing"
                @change="runActiveOpPreview"
              />
              <span class="space-y-0.5">
                <span class="block font-medium text-[hsl(var(--foreground))]">
                  同步将网盘 /cas/ 目录下的秒传副本移入回收站
                </span>
                <span class="block text-[11px] text-[hsl(var(--muted-foreground))]">
                  仅安全移入托管灾备目录的回收站，绝不触碰主盘原片，并自动阻断迅雷/光鸭物理强删。
                </span>
              </span>
            </label>

            <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] p-3 space-y-1.5">
              <div v-if="activePreviewing" class="flex items-center gap-2 text-[hsl(var(--muted-foreground))]">
                <Loader2 class="h-3.5 w-3.5 animate-spin" />
                正在执行预演...
              </div>
              <template v-else-if="activePreview">
                <div class="font-medium text-[hsl(var(--foreground))]">{{ activePreview.message }}</div>
                <div class="flex flex-wrap gap-3 text-[11px] text-[hsl(var(--muted-foreground))]">
                  <span v-if="activeModalMode === 'account'">
                    更新 .cas：<b>{{ activePreview.manifests_to_update ?? 0 }}</b> 份 / 移除 .cas：<b>{{ activePreview.manifests_to_remove ?? 0 }}</b> 份
                  </span>
                  <span>清理备源台账：<b>{{ activePreview.replica_records_count ?? 0 }}</b> 条</span>
                  <span v-if="activeDeleteRemote">
                    远端待回收：<b>{{ activePreview.remote_candidate_count ?? 0 }}</b> 个（{{ formatBytes(activePreview.remote_reclaimable_bytes || 0) }}）
                  </span>
                  <span v-if="activePreview.remote_blocked?.length" class="text-amber-600 dark:text-amber-400">
                    安全拦截：<b>{{ activePreview.remote_blocked.length }}</b> 个
                  </span>
                </div>
                <div
                  v-if="activePreview.remote_candidates?.length"
                  class="mt-1 max-h-32 overflow-auto rounded-lg border border-amber-500/30 bg-amber-500/5 p-2 font-mono text-[10.5px] text-amber-700 dark:text-amber-300 space-y-0.5"
                >
                  <div class="font-sans font-medium">待移入回收站的 /cas/ 副本：</div>
                  <div v-for="rc in activePreview.remote_candidates" :key="rc.replica_id" class="flex items-center justify-between gap-2" :title="rc.replica_path">
                    <span class="truncate">[{{ driveTypeLabel(rc.replica_drive_type) }}] {{ rc.replica_path }}</span>
                    <span class="shrink-0 text-[10px]">{{ formatBytes(rc.file_size || 0) }}</span>
                  </div>
                </div>
                <div
                  v-if="activePreview.remote_blocked?.length"
                  class="mt-1 max-h-24 overflow-auto rounded-lg border border-rose-500/30 bg-rose-500/5 p-2 text-[10.5px] text-rose-700 dark:text-rose-300 space-y-0.5"
                >
                  <div class="font-medium">已自动安全拦截（绝不物理强删或越界删除）：</div>
                  <div v-for="rb in activePreview.remote_blocked" :key="rb.replica_id" class="truncate" :title="rb.reason">
                    [{{ driveTypeLabel(rb.drive_type) }}] {{ rb.replica_path }} — {{ rb.reason }}
                  </div>
                </div>
              </template>
            </div>
          </div>

          <div class="flex items-center justify-end gap-2 border-t border-[hsl(var(--border))] px-5 py-3">
            <Button variant="outline" size="sm" :disabled="activeExecuting" @click="handleCloseActiveModal">取消</Button>
            <Button
              size="sm"
              class="bg-rose-600 text-white hover:bg-rose-700"
              :disabled="!canConfirmActiveOp"
              @click="handleConfirmActiveOp"
            >
              <Loader2 v-if="activeExecuting" class="mr-1 h-3.5 w-3.5 animate-spin" />
              <Trash2 v-else class="mr-1 h-3.5 w-3.5" />
              {{ activeExecuting ? '执行中...' : '确认移除' }}
            </Button>
          </div>
    </BaseModal>
  </SettingCard>
</template>
