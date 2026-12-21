<script setup lang="ts">
import BaseModal from '@/components/ui/BaseModal.vue'
import { ref, watch, computed } from 'vue'
import { useRouter } from 'vue-router'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import {
  Folder,
  FolderSync,
  FileText,
  Trash2,
  RotateCcw,
  ArrowUp,
  RefreshCw,
  X,
  Loader2,
  AlertTriangle,
  CheckSquare,
  Square,
  ShieldAlert,
} from 'lucide-vue-next'
import {
  listDriveAccountFiles,
  trashDriveAccountFiles,
  listDriveAccountTrash,
  restoreDriveAccountTrash,
  cleanDriveAccountNativeTrash,
  type DriveFileEntry,
  type DriveTrashEntry,
  type DriveTrashResult,
} from '@/api/opsCenter'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { useToast } from '@/composables/useToast'
import { parseServerDate } from '@/lib/datetime'

const router = useRouter()
const { toast } = useToast()
const { confirm: confirmDialog } = useConfirmDialog()

function openInLibraryRepair(targetPath: string) {
  if (!props.accountId) return
  const clean = (targetPath || '/').trim() || '/'
  emit('close')
  void router.push({
    path: '/organize/files',
    query: { account_id: String(props.accountId), path: clean },
  })
}

const props = defineProps<{
  open: boolean
  accountId: number | null
  accountName: string
  driveType: string
  canWrite: boolean
}>()

const emit = defineEmits<{ close: [] }>()

const activeTab = ref<'files' | 'trash'>('files')
const currentPath = ref('/')
const pathStack = ref<Array<{ path: string; fid: string | null }>>([{ path: '/', fid: null }])
const filesLoading = ref(false)
const filesError = ref('')
const files = ref<DriveFileEntry[]>([])
const selectedFids = ref<Set<string>>(new Set())

// R2-149 / R2-151 / R2-152: 驱动删除语义与回收站能力状态
const deleteSemantics = ref<'recycle' | 'permanent' | 'unknown'>('unknown')
const supportsRecycle = ref<boolean>(false)
const softDeleteEnabled = ref<boolean>(false)

// Dry-run confirmation state
const previewingTrash = ref(false)
const executingTrash = ref(false)
type TrashPreview = DriveTrashResult & { will_permanent?: boolean }
const trashPreview = ref<TrashPreview | null>(null)
const confirmChecked = ref(false)
const forcePermanent = ref(false)

// Recycle bin / soft-delete tab state
const trashLoading = ref(false)
const trashError = ref('')
const trashSupported = ref(true)
const trashSource = ref<'native' | 'soft_delete' | 'unsupported'>('native')
const trashScope = ref<'auto' | 'soft_delete' | 'native'>('auto')
const nativeRecycleAvailable = ref(false)
const softDeleteAvailable = ref(false)
const trashRestorable = ref(true)
const trashCleanable = ref(false)
const trashMessage = ref('')
const trashItems = ref<DriveTrashEntry[]>([])
const restoringIds = ref<Set<string>>(new Set())
const cleaningNativeIds = ref<Set<string>>(new Set())
const cleaningAllNative = ref(false)

const selectedList = computed(() => files.value.filter((f) => selectedFids.value.has(f.fid)))

// R2-151: 当前即将执行的删除是否为不可恢复的彻底删除
const effectivePermanent = computed(() => {
  if (typeof trashPreview.value?.will_permanent === 'boolean') return trashPreview.value.will_permanent
  const sem = trashPreview.value?.delete_semantics || deleteSemantics.value
  const willSoft = trashPreview.value ? Boolean(trashPreview.value.will_soft_delete) && !forcePermanent.value : softDeleteEnabled.value && !forcePermanent.value
  if (willSoft) return false
  return sem === 'permanent' || sem === 'unknown'
})

const effectiveUnknown = computed(() => {
  const sem = trashPreview.value?.delete_semantics || deleteSemantics.value
  return sem === 'unknown'
})

const effectiveSoftDelete = computed(() => {
  if (forcePermanent.value) return false
  if (trashPreview.value) return Boolean(trashPreview.value.will_soft_delete)
  return softDeleteEnabled.value
})

// 列表按钮文案按删除语义分级（R2-149 / R2-151 / R2-152）
const primaryDeleteLabel = computed(() => {
  if (softDeleteEnabled.value) return '软删至隔离区'
  if (deleteSemantics.value === 'recycle') return '移入回收站'
  return '彻底删除'
})

const trashTabDisabled = computed(() => !supportsRecycle.value && !softDeleteEnabled.value && !trashSupported.value)
const trashTabLabel = computed(() => (trashSource.value === 'soft_delete' || softDeleteEnabled.value ? '软删隔离区' : '网盘回收站'))
const trashTabTooltip = computed(() =>
  trashTabDisabled.value
    ? '该网盘暂不支持在面板内查看/还原回收站，请到网盘 App 或官网操作'
    : trashSource.value === 'soft_delete' || softDeleteEnabled.value
      ? '查看本账号软删除至 /_回收 的隔离记录并支持一键还原'
      : '查看并还原网盘原生回收站记录',
)

function formatBytes(bytes?: number | null): string {
  if (!bytes || bytes <= 0) return '-'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let val = bytes
  let idx = 0
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024
    idx += 1
  }
  return `${val >= 100 ? val.toFixed(0) : val.toFixed(1)} ${units[idx]}`
}

function formatDeletedAt(raw?: string | number | null): string {
  if (raw == null || raw === '') return ''
  if (typeof raw === 'number') {
    const ms = raw > 1e12 ? raw : raw * 1000
    const d = new Date(ms)
    return Number.isNaN(d.getTime()) ? '' : d.toLocaleString()
  }
  const d = parseServerDate(String(raw))
  return d ? d.toLocaleString() : String(raw)
}

async function loadFiles(path = currentPath.value, fid: string | null = null) {
  if (!props.accountId) return
  filesLoading.value = true
  filesError.value = ''
  selectedFids.value = new Set()
  try {
    const res = await listDriveAccountFiles(props.accountId, { path, fid })
    currentPath.value = res.path || path
    files.value = res.items || []
    if (res.delete_semantics) deleteSemantics.value = res.delete_semantics
    if (typeof res.supports_recycle === 'boolean') supportsRecycle.value = res.supports_recycle
    if (typeof res.soft_delete_enabled === 'boolean') softDeleteEnabled.value = res.soft_delete_enabled
    trashSupported.value = Boolean(supportsRecycle.value || softDeleteEnabled.value)
    if (softDeleteEnabled.value && !supportsRecycle.value) {
      trashSource.value = 'soft_delete'
    } else if (supportsRecycle.value) {
      trashSource.value = 'native'
    } else {
      trashSource.value = 'unsupported'
    }
  } catch (e: any) {
    filesError.value = e?.message || '读取目录失败'
    files.value = []
  } finally {
    filesLoading.value = false
  }
}

function enterFolder(item: DriveFileEntry) {
  if (!item.is_dir) return
  pathStack.value.push({ path: item.path, fid: item.fid })
  void loadFiles(item.path, item.fid)
}

function goUp() {
  if (pathStack.value.length <= 1) return
  pathStack.value.pop()
  const top = pathStack.value[pathStack.value.length - 1]
  void loadFiles(top.path, top.fid)
}

function toggleSelect(fid: string) {
  const next = new Set(selectedFids.value)
  if (next.has(fid)) next.delete(fid)
  else next.add(fid)
  selectedFids.value = next
}

async function requestTrashPreview(targetFids: string[], skipSoftDelete = false) {
  const accountId = props.accountId
  if (!accountId || !targetFids.length || previewingTrash.value || executingTrash.value) return
  previewingTrash.value = true
  confirmChecked.value = false
  trashPreview.value = null
  forcePermanent.value = skipSoftDelete
  try {
    const res: TrashPreview = await trashDriveAccountFiles(accountId, {
      fids: targetFids,
      dry_run: true,
      confirm: false,
      permanent: effectivePermanent.value,
    })
    if (!props.open || props.accountId !== accountId) return
    const permanent = res.will_permanent ?? (res.delete_semantics !== 'recycle' && !res.will_soft_delete)
    if (permanent && !res.preview_token) {
      toast.error('无法核对彻底删除目标，请刷新目录后重试')
      return
    }
    trashPreview.value = res
    if (res.delete_semantics) deleteSemantics.value = res.delete_semantics
    if (typeof res.soft_delete_available === 'boolean') softDeleteEnabled.value = res.soft_delete_available
  } catch (e: any) {
    toast.error(e?.message || '删除预览失败')
  } finally {
    previewingTrash.value = false
  }
}

async function executeConfirmedTrash() {
  if (!props.accountId || !trashPreview.value || !confirmChecked.value || executingTrash.value) return
  if (trashPreview.value.account_id !== props.accountId || (effectivePermanent.value && !trashPreview.value.preview_token)) return
  const fids = (trashPreview.value.targets || []).map((t) => t.fid).filter(Boolean)
  if (!fids.length) return
  executingTrash.value = true
  try {
    const res = await trashDriveAccountFiles(props.accountId, {
      fids,
      dry_run: false,
      confirm: true,
      permanent: effectivePermanent.value,
      ...(trashPreview.value.preview_token ? { preview_token: trashPreview.value.preview_token } : {}),
    })
    toast.success(res.message || `已处理 ${res.trashed_count ?? fids.length} 项`)
    trashPreview.value = null
    confirmChecked.value = false
    forcePermanent.value = false
    const top = pathStack.value[pathStack.value.length - 1]
    await loadFiles(top.path, top.fid)
  } catch (e: any) {
    toast.error(e?.message || (effectivePermanent.value ? '彻底删除失败' : '删除失败'))
  } finally {
    executingTrash.value = false
  }
}

async function loadTrashList(scopeOverride?: 'auto' | 'soft_delete' | 'native') {
  if (!props.accountId) return
  if (scopeOverride) trashScope.value = scopeOverride
  trashLoading.value = true
  trashError.value = ''
  try {
    const res = await listDriveAccountTrash(props.accountId, {
      page: 1,
      size: 50,
      scope: trashScope.value,
    })
    trashSupported.value = Boolean(res.supported)
    trashSource.value = res.source || (res.supported ? 'native' : 'unsupported')
    if (res.delete_semantics) deleteSemantics.value = res.delete_semantics
    if (typeof res.supports_recycle === 'boolean') supportsRecycle.value = res.supports_recycle
    nativeRecycleAvailable.value = Boolean(res.native_recycle_available)
    softDeleteAvailable.value = Boolean(res.soft_delete_available)
    trashRestorable.value = typeof res.restorable === 'boolean' ? res.restorable : true
    trashCleanable.value = Boolean(res.cleanable)
    trashMessage.value = res.message || ''
    trashItems.value = res.items || []
  } catch (e: any) {
    trashError.value = e?.message || '读取回收站失败'
    trashItems.value = []
  } finally {
    trashLoading.value = false
  }
}

async function handleRestore(recordId: string) {
  if (!props.accountId || !recordId) return
  restoringIds.value.add(recordId)
  try {
    const res = await restoreDriveAccountTrash(props.accountId, [recordId])
    toast.success(res.message || '已还原')
    await loadTrashList()
  } catch (e: any) {
    toast.error(e?.message || '还原失败')
  } finally {
    restoringIds.value.delete(recordId)
  }
}

async function handleCleanNativeItem(item: DriveTrashEntry) {
  if (!props.accountId || !item.record_id) return
  const ok = await confirmDialog({
    title: `确认彻底删除「${item.name}」？`,
    description: '将从网盘官方原生回收站彻底清除该条目，操作不可恢复（不影响 /_回收 软删隔离区）。',
    confirmText: '彻底删除',
    variant: 'destructive',
  })
  if (!ok) return
  cleaningNativeIds.value.add(item.record_id)
  try {
    const res = await cleanDriveAccountNativeTrash(props.accountId, {
      record_ids: [item.record_id],
      confirm: true,
    })
    toast.success(res.message || '已彻底删除')
    await loadTrashList('native')
  } catch (e: any) {
    toast.error(e?.response?.data?.message || e?.message || '彻底删除失败')
  } finally {
    cleaningNativeIds.value.delete(item.record_id)
  }
}

async function handleCleanAllNative() {
  if (!props.accountId || cleaningAllNative.value) return
  const ok = await confirmDialog({
    title: `确认清空「${props.accountName}」官方回收站？`,
    description: '清空后该账号网盘官方回收站内的全部条目将被彻底删除且不可恢复；如需找回请先前往网盘客户端还原。',
    confirmText: '确认清空',
    variant: 'destructive',
  })
  if (!ok) return
  cleaningAllNative.value = true
  try {
    const res = await cleanDriveAccountNativeTrash(props.accountId, {
      record_ids: null,
      confirm: true,
    })
    toast.success(res.message || '已清空官方原生回收站')
    await loadTrashList('native')
  } catch (e: any) {
    toast.error(e?.response?.data?.message || e?.message || '清空原生回收站失败')
  } finally {
    cleaningAllNative.value = false
  }
}

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen && props.accountId) {
      activeTab.value = 'files'
      trashScope.value = 'auto'
      nativeRecycleAvailable.value = false
      softDeleteAvailable.value = false
      currentPath.value = '/'
      pathStack.value = [{ path: '/', fid: null }]
      trashPreview.value = null
      confirmChecked.value = false
      forcePermanent.value = false
      void loadFiles('/', null)
    }
  },
)

watch(activeTab, (tab) => {
  if (tab === 'trash' && props.open && props.accountId) {
    void loadTrashList()
  }
})

function changeDeleteMode(event: Event) {
  if (!trashPreview.value) return
  void requestTrashPreview(trashPreview.value.targets.map((t) => t.fid), (event.target as HTMLInputElement).checked)
}
</script>

<template>
  <BaseModal
      :open="Boolean(open)"
      hide-header
      width="max-w-3xl"
      z-class="z-[90]"
      content-class="h-[82dvh]"
      @close="emit('close')"
    >
        <!-- Header -->
        <div class="modal-bar flex items-center justify-between border-b border-[hsl(var(--border))] px-5 py-3.5">
          <div class="flex items-center gap-2 min-w-0">
            <Trash2 class="h-4 w-4 text-[hsl(var(--primary))] shrink-0" />
            <h3 class="truncate text-sm font-semibold text-[hsl(var(--foreground))]">
              网盘文件与回收站 · {{ accountName }}
            </h3>
            <Badge variant="outline" class="text-[10px]">{{ driveType }}</Badge>
            <Badge
              v-if="deleteSemantics === 'permanent'"
              variant="outline"
              class="border-rose-500/40 bg-rose-500/10 text-[10px] text-rose-600 dark:text-rose-300"
            >
              {{ softDeleteEnabled ? '软删保护' : '彻底删除' }}
            </Badge>
          </div>
          <button type="button" class="icon-action h-8 w-8" aria-label="关闭窗口" @click="emit('close')">
            <X class="h-4 w-4" />
          </button>
        </div>

        <!-- Tabs -->
        <div class="flex items-center justify-between gap-2 border-b border-[hsl(var(--border))] px-5 py-2">
          <div class="flex items-center gap-1.5">
            <button
              type="button"
              class="rounded-full px-3 py-1 text-xs font-medium transition-colors cursor-pointer"
              :class="activeTab === 'files' ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]' : 'text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))]'"
              @click="activeTab = 'files'"
            >
              文件浏览
            </button>
            <button
              type="button"
              class="rounded-full px-3 py-1 text-xs font-medium transition-colors"
              :class="
                trashTabDisabled
                  ? 'cursor-not-allowed opacity-45 text-[hsl(var(--muted-foreground))]'
                  : activeTab === 'trash'
                    ? 'cursor-pointer bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]'
                    : 'cursor-pointer text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))]'
              "
              :disabled="trashTabDisabled"
              :title="trashTabTooltip"
              :aria-label="trashTabTooltip"
              @click="!trashTabDisabled && (activeTab = 'trash')"
            >
              {{ trashTabLabel }}
            </button>
          </div>
          <div class="flex items-center gap-1.5">
            <Button
              v-if="activeTab === 'files' && canWrite && selectedList.length > 0"
              size="sm"
              variant="destructive"
              class="h-7 text-xs"
              :disabled="previewingTrash"
              @click="requestTrashPreview(selectedList.map((x) => x.fid))"
            >
              <Trash2 class="mr-1 h-3 w-3" />
              {{ primaryDeleteLabel }} ({{ selectedList.length }})
            </Button>
            <Button
              size="sm"
              variant="ghost"
              class="h-7 px-2 text-xs"
              aria-label="刷新当前列表"
              @click="activeTab === 'files' ? loadFiles(pathStack[pathStack.length - 1].path, pathStack[pathStack.length - 1].fid) : loadTrashList()"
            >
              <RefreshCw class="h-3.5 w-3.5" :class="{ 'animate-spin': filesLoading || trashLoading }" />
            </Button>
          </div>
        </div>

        <!-- Files tab -->
        <template v-if="activeTab === 'files'">
          <div class="flex flex-wrap items-center justify-between gap-2 border-b border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] px-5 py-2 text-xs">
            <span class="truncate text-[hsl(var(--muted-foreground))]">当前目录：{{ currentPath }}</span>
            <div class="flex shrink-0 items-center gap-3">
              <button
                v-if="accountId"
                type="button"
                class="inline-flex items-center gap-1 font-medium text-emerald-600 hover:underline dark:text-emerald-400 cursor-pointer"
                title="携带当前账号与目录路径，直达「整理 → 文件管理」执行手动整理 / 移动 / 刮削"
                @click="openInLibraryRepair(currentPath)"
              >
                <FolderSync class="h-3.5 w-3.5" /> 在文件管理中整理
              </button>
              <button
                type="button"
                class="inline-flex items-center gap-1 text-[hsl(var(--primary))] hover:underline disabled:opacity-40 cursor-pointer"
                :disabled="pathStack.length <= 1"
                @click="goUp"
              >
                <ArrowUp class="h-3.5 w-3.5" /> 返回上级
              </button>
            </div>
          </div>

          <!-- Secondary confirmation panel (R2-151 / R2-152) -->
          <div
            v-if="trashPreview"
            class="border-b px-5 py-3 text-xs space-y-2.5"
            :class="
              effectivePermanent
                ? 'border-rose-500/50 bg-rose-500/10'
                : 'border-amber-500/40 bg-amber-500/10'
            "
          >
            <div
              class="flex items-start gap-2"
              :class="effectivePermanent ? 'text-rose-700 dark:text-rose-300' : 'text-amber-700 dark:text-amber-300'"
            >
              <ShieldAlert v-if="effectivePermanent" class="mt-0.5 h-4 w-4 shrink-0" />
              <AlertTriangle v-else class="mt-0.5 h-4 w-4 shrink-0" />
              <div class="min-w-0 flex-1 space-y-1">
                <div class="font-semibold">
                  <template v-if="effectivePermanent">
                    警告：此操作将彻底删除以下 {{ trashPreview.targets.length }} 个项目（不可恢复）
                  </template>
                  <template v-else>
                    {{ trashPreview.message }}
                  </template>
                </div>
                <div v-if="effectiveUnknown" class="text-[11px] font-medium">
                  该网盘删除语义未确认，按不可恢复对待，请谨慎核对！
                </div>
                <div class="max-h-24 overflow-y-auto space-y-0.5 text-[11px]">
                  <div v-for="t in trashPreview.targets" :key="t.fid" class="truncate">
                    · {{ t.path || t.name }}
                  </div>
                </div>
              </div>
            </div>

            <!-- 软删除账号支持切换为强制彻底删除（默认关闭） -->
            <div v-if="trashPreview.soft_delete_available" class="flex items-center gap-2 text-[11px] text-[hsl(var(--muted-foreground))]">
              <label class="inline-flex items-center gap-1.5 cursor-pointer">
                <input :checked="forcePermanent" :disabled="executingTrash" type="checkbox" class="h-3.5 w-3.5 rounded accent-rose-600" @change="changeDeleteMode" />
                <span>跳过软删隔离区，直接彻底删除（不可恢复）</span>
              </label>
            </div>

            <div class="flex flex-wrap items-center justify-between gap-2">
              <label class="inline-flex items-center gap-1.5 cursor-pointer text-[hsl(var(--foreground))]">
                <input
                  v-model="confirmChecked"
                  type="checkbox"
                  class="h-3.5 w-3.5 rounded"
                  :class="effectivePermanent ? 'accent-rose-600' : 'accent-amber-600'"
                />
                <span v-if="effectivePermanent" class="font-medium text-rose-700 dark:text-rose-300">
                  我已核对列表，确认<strong>彻底删除</strong>（不可恢复，操作将写入运行日志）
                </span>
                <span v-else-if="effectiveSoftDelete">
                  我已核对列表，确认软删移入隔离区 /_回收（保留 {{ trashPreview.keep_days || 30 }} 天，操作将写入运行日志）
                </span>
                <span v-else>
                  我已核对列表，确认移入网盘回收站（操作将写入运行日志）
                </span>
              </label>
              <div class="flex items-center gap-2">
                <Button size="sm" variant="outline" class="h-7 text-xs" @click="trashPreview = null">取消</Button>
                <Button
                  size="sm"
                  variant="destructive"
                  class="h-7 text-xs"
                  :disabled="!confirmChecked || executingTrash"
                  @click="executeConfirmedTrash"
                >
                  <Loader2 v-if="executingTrash" class="mr-1 h-3 w-3 animate-spin" />
                  {{ effectivePermanent ? '彻底删除' : effectiveSoftDelete ? '确认软删除' : '确认移入回收站' }}
                </Button>
              </div>
            </div>
          </div>

          <div class="flex-1 overflow-y-auto px-5 py-3">
            <div v-if="filesLoading" class="flex items-center justify-center py-12">
              <Loader2 class="h-5 w-5 animate-spin text-[hsl(var(--muted-foreground))]" />
            </div>
            <div v-else-if="filesError" class="py-10 text-center text-xs text-rose-500">{{ filesError }}</div>
            <div v-else-if="!files.length" class="py-10 text-center text-xs text-[hsl(var(--muted-foreground))]">当前目录为空</div>
            <div v-else class="space-y-0.5">
              <div
                v-for="item in files"
                :key="item.fid"
                class="flex items-center gap-2 rounded-lg px-2.5 py-2 text-sm transition-colors hover:bg-[hsl(var(--accent))]"
              >
                <button
                  v-if="canWrite"
                  type="button"
                  class="shrink-0 text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--primary))] cursor-pointer"
                  :aria-label="`选择 ${item.name}`"
                  @click="toggleSelect(item.fid)"
                >
                  <component :is="selectedFids.has(item.fid) ? CheckSquare : Square" class="h-4 w-4" />
                </button>
                <div
                  class="flex min-w-0 flex-1 items-center gap-2"
                  :class="item.is_dir ? 'cursor-pointer' : ''"
                  @click="item.is_dir && enterFolder(item)"
                >
                  <component
                    :is="item.is_dir ? Folder : FileText"
                    class="h-4 w-4 shrink-0"
                    :class="item.is_dir ? 'text-amber-500' : 'text-[hsl(var(--muted-foreground))]'"
                  />
                  <span class="truncate text-[hsl(var(--foreground))]" :title="item.path">{{ item.name }}</span>
                </div>
                <span class="shrink-0 text-[11px] tabular-nums text-[hsl(var(--muted-foreground))]">
                  {{ item.is_dir ? '目录' : formatBytes(item.size) }}
                </span>
                <Button
                  v-if="item.is_dir && accountId"
                  size="sm"
                  variant="ghost"
                  class="h-7 px-2 text-xs text-emerald-600 hover:text-emerald-700 dark:text-emerald-400"
                  title="在「整理 → 文件管理」中打开此目录（支持手动整理 / 移动 / 刮削）"
                  :aria-label="`在文件管理中打开 ${item.name}`"
                  @click.stop="openInLibraryRepair(item.path || `${currentPath.replace(/\/+$/, '')}/${item.name}`)"
                >
                  <FolderSync class="h-3.5 w-3.5" />
                </Button>
                <Button
                  v-if="canWrite"
                  size="sm"
                  variant="ghost"
                  class="h-7 px-2 text-xs text-rose-500 hover:text-rose-600"
                  :title="`${primaryDeleteLabel}（先预览二次确认）`"
                  :aria-label="`${primaryDeleteLabel} ${item.name}`"
                  :disabled="previewingTrash"
                  @click="requestTrashPreview([item.fid])"
                >
                  <Trash2 class="h-3.5 w-3.5" />
                </Button>
              </div>
            </div>
          </div>
        </template>

        <!-- Recycle bin / Soft delete tab -->
        <template v-else>
          <div class="flex-1 overflow-y-auto px-5 py-3">
            <!-- D-51: 天翼等同时具备 /_回收 软删保护与官方原生回收站的网盘，提供明确视图切换 -->
            <div
              v-if="softDeleteAvailable && nativeRecycleAvailable"
              class="mb-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/40 px-3 py-2 text-xs"
            >
              <div class="flex items-center gap-1.5">
                <button
                  type="button"
                  class="rounded-md px-2.5 py-1 text-xs font-medium transition-colors cursor-pointer"
                  :class="
                    trashSource === 'soft_delete'
                      ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))] shadow-sm'
                      : 'text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))]'
                  "
                  @click="loadTrashList('soft_delete')"
                >
                  软删隔离区 (/_回收)
                </button>
                <button
                  type="button"
                  class="rounded-md px-2.5 py-1 text-xs font-medium transition-colors cursor-pointer"
                  :class="
                    trashSource === 'native'
                      ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))] shadow-sm'
                      : 'text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))]'
                  "
                  @click="loadTrashList('native')"
                >
                  官方原生回收站
                </button>
              </div>
              <Button
                v-if="canWrite && trashSource === 'native' && trashCleanable && trashItems.length"
                size="sm"
                variant="destructive"
                class="h-7 px-2.5 text-xs"
                :disabled="cleaningAllNative || trashLoading"
                @click="handleCleanAllNative"
              >
                <Loader2 v-if="cleaningAllNative" class="mr-1 h-3 w-3 animate-spin" />
                <Trash2 v-else class="mr-1 h-3 w-3" />
                清空全部原生回收站
              </Button>
            </div>
            <div
              v-if="trashSource === 'soft_delete' && trashMessage"
              class="mb-3 rounded-lg border border-amber-500/35 bg-amber-500/10 px-3 py-2 text-[11px] text-amber-700 dark:text-amber-300"
            >
              {{ trashMessage }}
            </div>
            <div
              v-else-if="trashSource === 'native' && !trashRestorable"
              class="mb-3 rounded-lg border border-rose-500/35 bg-rose-500/10 px-3 py-2 text-[11px] text-rose-700 dark:text-rose-300"
            >
              {{ trashMessage || '当前为网盘官方原生回收站：清空后彻底不可恢复；面板仅支持查看与彻底清空，如需还原请前往官方客户端。' }}
            </div>
            <div v-if="trashLoading" class="flex items-center justify-center py-12">
              <Loader2 class="h-5 w-5 animate-spin text-[hsl(var(--muted-foreground))]" />
            </div>
            <div v-else-if="trashError" class="py-10 text-center text-xs text-rose-500">{{ trashError }}</div>
            <div v-else-if="!trashSupported" class="py-10 text-center text-xs text-[hsl(var(--muted-foreground))]">
              {{ trashMessage || '该网盘暂不支持在面板内查看/还原回收站，请到网盘 App 或官网操作' }}
            </div>
            <div v-else-if="!trashItems.length" class="py-10 text-center text-xs text-[hsl(var(--muted-foreground))]">
              {{ trashSource === 'soft_delete' ? '软删隔离区为空' : '官方原生回收站为空' }}
            </div>
            <div v-else class="space-y-1.5">
              <div
                v-for="item in trashItems"
                :key="item.record_id"
                class="flex items-center justify-between gap-2 rounded-lg border border-[hsl(var(--border))] px-3 py-2 text-xs"
              >
                <div class="min-w-0 flex-1">
                  <div class="truncate font-medium text-[hsl(var(--foreground))]">{{ item.name }}</div>
                  <div v-if="item.src_path" class="mt-0.5 truncate font-mono text-[10px] text-[hsl(var(--muted-foreground))]" :title="item.src_path">
                    原路径：{{ item.src_path }}
                  </div>
                  <div v-if="item.dst_path" class="truncate font-mono text-[10px] text-[hsl(var(--muted-foreground))]" :title="item.dst_path">
                    隔离区：{{ item.dst_path }}
                  </div>
                  <div class="mt-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
                    {{ item.is_dir ? '目录' : formatBytes(item.size) }}
                    <span v-if="formatDeletedAt(item.deleted_at)"> · 删除于 {{ formatDeletedAt(item.deleted_at) }}</span>
                    <span v-if="item.left_days != null"> · 剩余 {{ item.left_days }} 天</span>
                  </div>
                </div>
                <div class="flex shrink-0 items-center gap-1.5">
                  <Button
                    v-if="canWrite && trashSupported && trashRestorable"
                    size="sm"
                    variant="outline"
                    class="h-7 px-2.5 text-xs shrink-0"
                    :disabled="restoringIds.has(item.record_id)"
                    @click="handleRestore(item.record_id)"
                  >
                    <RotateCcw class="mr-1 h-3 w-3" :class="{ 'animate-spin': restoringIds.has(item.record_id) }" />
                    还原
                  </Button>
                  <Button
                    v-if="canWrite && trashSource === 'native' && trashCleanable"
                    size="sm"
                    variant="ghost"
                    class="h-7 px-2 text-xs text-rose-600 hover:text-rose-700 shrink-0"
                    :disabled="cleaningNativeIds.has(item.record_id)"
                    @click="handleCleanNativeItem(item)"
                  >
                    <Loader2 v-if="cleaningNativeIds.has(item.record_id)" class="mr-1 h-3 w-3 animate-spin" />
                    <Trash2 v-else class="mr-1 h-3 w-3" />
                    彻底删除
                  </Button>
                </div>
              </div>
            </div>
          </div>
        </template>
      </BaseModal>
</template>
