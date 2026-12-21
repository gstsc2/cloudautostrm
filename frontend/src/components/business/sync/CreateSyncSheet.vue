<script setup lang="ts">
import { ref, watch, computed, reactive } from 'vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import BaseModal from '@/components/ui/BaseModal.vue'
import { Folder, FolderOpen, Loader2, ArrowUp, RefreshCw, FileText, X } from 'lucide-vue-next'
import { useToast } from '@/composables/useToast'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { useCreateSyncTaskMutation, useUpdateSyncTaskMutation } from '@/hooks/mutations/sync'
import { useDriveAccountsQuery } from '@/hooks/queries/extensions'
import { useTasksQuery } from '@/hooks/queries/tasks'
import { browseDriveAccountFiles, browseLocalSync } from '@/api/syncTasks'
import { browseOpenList } from '@/api/openlist'
import type { DriveAccountItem } from '@/types/extensions'
import type { SyncEndpointType, SyncTaskItem } from '@/types/syncTasks'
import { extractErrorMessage } from '@/lib/driveAuth'
import { driveTypeLabel } from '@/utils/driveType'

interface Props {
  open: boolean
  editTask?: SyncTaskItem | null
  openlistConfigured?: boolean
}

const props = withDefaults(defineProps<Props>(), {
  editTask: null,
  openlistConfigured: true,
})

const emit = defineEmits<{
  close: []
  'open-openlist': []
}>()

const { toast } = useToast()
const { confirm } = useConfirmDialog()
const createMutation = useCreateSyncTaskMutation()
const updateMutation = useUpdateSyncTaskMutation()
const { data: accountsData } = useDriveAccountsQuery()
const { data: dramaTasks } = useTasksQuery()

const SUPPORTED_NETDISK_DRIVE_TYPES = ['115', 'cloud139', 'cloud189', 'uc', 'quark', 'guangya'] as const
const NATIVE_SYNC_DST_DRIVES = ['cloud189', '115', 'cloud139'] as const

const availableAccounts = computed(() =>
  (accountsData.value ?? [])
    .filter((a) => a.enabled && (SUPPORTED_NETDISK_DRIVE_TYPES as readonly string[]).includes(a.drive_type))
    .sort((a, b) => (a.is_default ? -1 : b.is_default ? 1 : a.name.localeCompare(b.name))),
)

function sourceRestriction(account: DriveAccountItem) {
  const role = String(account.account_role ?? '')
  if (role === 'sub_player' || role === 'playback_only') return '此账号仅用于播放，不能作为同步源，请改选其他账号'
  if (role === 'cas_backup') return '此账号仅用于备份，不能作为同步源，请改选其他账号'
  return ''
}

const isEditing = computed(() => !!props.editTask)
const title = computed(() => (isEditing.value ? '编辑同步任务' : '新建同步任务'))

// Form state (default to out-of-the-box netdisk -> netdisk)
const name = ref('')
const enabled = ref(true)
const sourceType = ref<SyncEndpointType>('netdisk')
const sourceAccountId = ref<number | null>(null)
const sourcePath = ref('/')
const targetType = ref<SyncEndpointType | ''>('netdisk')
const targetAccountId = ref<number | null>(null)
const targetPath = ref('/')
const mode = ref<'one_way' | 'two_way'>('one_way')
const overwrite = ref(false)
const deleteExtras = ref(false)
const forceRefresh = ref(false)
const autoWash = ref(true)
const deleteSourceAfterSync = ref(false)
const fakeExt = ref('')
const forceWashMd5 = ref(false)
const concurrency = ref(4)
const requestIntervalSeconds = ref(0)
const openlistCopyBatchSize = ref(200)
const dramaTaskUids = ref<string[]>([])
const form = reactive({
  name, enabled, sourceType, sourceAccountId, sourcePath, targetType, targetAccountId, targetPath,
  mode, overwrite, deleteExtras, forceRefresh, autoWash, deleteSourceAfterSync, fakeExt, forceWashMd5,
  concurrency, requestIntervalSeconds, openlistCopyBatchSize, dramaTaskUids,
})
const initialForm = ref('')
const isDirty = computed(() => props.open && JSON.stringify(form) !== initialForm.value)
const isNativeSync = computed(() => sourceType.value === 'netdisk' && targetType.value === 'netdisk')
const sourceRestrictionText = computed(() => {
  if (sourceType.value !== 'netdisk') return ''
  const account = accountsData.value?.find(a => a.id === sourceAccountId.value)
  return account ? sourceRestriction(account) : ''
})

function ensureSupportedMode() {
  if (isNativeSync.value && mode.value === 'two_way') {
    mode.value = 'one_way'
    // 切换模式时不要自动启用只在单向同步时生效的删除操作。
    deleteExtras.value = false
    deleteSourceAfterSync.value = false
  }
}
watch([isNativeSync, mode], ensureSupportedMode)

const dramaTasksLoaded = computed(() => dramaTasks.value !== undefined)
const validDramaUidSet = computed(() => new Set((dramaTasks.value ?? []).map((dt) => String(dt.task_uid || '').trim()).filter(Boolean)))
const orphanDramaUids = computed(() =>
  dramaTasksLoaded.value ? dramaTaskUids.value.filter((uid) => !validDramaUidSet.value.has(uid)) : [],
)

function removeDramaTask(uid: string) {
  dramaTaskUids.value = dramaTaskUids.value.filter((u) => u !== uid)
}

function clearDramaTasks() {
  dramaTaskUids.value = []
}

const targetDriveType = computed(() => {
  if (targetType.value !== 'netdisk' || targetAccountId.value == null) return ''
  const acc = availableAccounts.value.find((a) => a.id === targetAccountId.value)
  return acc?.drive_type ?? ''
})
const showAutoWash = computed(() => targetDriveType.value === 'cloud139')

function isNativeWriteSupported(driveType: string): boolean {
  return (NATIVE_SYNC_DST_DRIVES as readonly string[]).includes(driveType)
}

function isTargetTypeUnsupported(t: SyncEndpointType): boolean {
  const s = sourceType.value
  if (s === 'netdisk' && t !== 'netdisk') return true
  if (s !== 'netdisk' && t === 'netdisk') return true
  return false
}

function targetTypeOptionLabel(t: SyncEndpointType): string {
  const s = sourceType.value
  if (t === 'local') {
    return s === 'netdisk' ? '本地路径（原生网盘不支持直连本地，请改用 OpenList）' : '本地路径'
  }
  if (t === 'netdisk') {
    if (s === 'local') return '网盘（不支持与本地直连，请改用 OpenList）'
    if (s === 'openlist') return '网盘（不支持与 OpenList 混搭）'
    return '网盘（原生直写仅支持天翼 189 / 115 / 移动 139）'
  }
  return s === 'netdisk' ? 'OpenList（不支持与原生网盘混搭，请将源端也改为 OpenList）' : 'OpenList'
}

function directoryKey(path: string, local: boolean) {
  const normalized = path.trim().replaceAll('\\', '/')
  if (!normalized) return ''
  const windows = local && /^(?:[a-z]:\/|\/\/[^/])/i.test(normalized)
  const parts: string[] = []
  for (const part of normalized.split('/')) {
    if (!part || part === '.') continue
    if (part === '..') parts.pop()
    else parts.push(part)
  }
  // 末尾保留分隔符，避免把 /a 和 /ab 误判为上下级目录。
  const key = parts.length ? `/${parts.join('/')}/` : '/'
  return !local || windows ? key.toLowerCase() : key
}

const comboWarning = computed<{ level: 'warn' | 'info'; text: string; showOpenListAction?: boolean } | null>(() => {
  const s = sourceType.value
  const t = targetType.value
  const sameAccount = isNativeSync.value && !!sourceAccountId.value && sourceAccountId.value === targetAccountId.value
  if (sameAccount || (s === t && (s === 'local' || s === 'openlist'))) {
    const src = directoryKey(sourcePath.value, s === 'local')
    const dst = directoryKey(targetPath.value, s === 'local')
    if (src && dst && (src.startsWith(dst) || dst.startsWith(src))) {
      return {
        level: 'warn',
        text: sameAccount
          ? '同一网盘账号下，源目录与目标目录不能相同或互相包含，以免反复复制文件'
          : '源目录与目标目录不能相同或互相包含，请修改路径',
        showOpenListAction: s === 'openlist' && !props.openlistConfigured,
      }
    }
  }
  if ((s === 'netdisk' && t === 'openlist') || (s === 'openlist' && t === 'netdisk')) {
    return {
      level: 'warn',
      text: '不支持「原生网盘」与「OpenList」混搭：请将两端都选为「网盘」（支持直写天翼 189 / 115 / 移动 139），或将两端都选为「OpenList」。',
    }
  }
  if ((s === 'local' && t === 'netdisk') || (s === 'netdisk' && t === 'local')) {
    return {
      level: 'warn',
      text: '不支持「本地 ↔ 原生网盘」直连同步：如需 NAS 本地与网盘互传，请将网盘端改选为「OpenList」并在同步页右上角配置 OpenList 地址。',
      showOpenListAction: !props.openlistConfigured,
    }
  }
  if (
    s === 'netdisk' &&
    t === 'netdisk' &&
    targetDriveType.value &&
    !isNativeWriteSupported(targetDriveType.value)
  ) {
    return {
      level: 'warn',
      text: `原生网盘直写当前支持天翼 189 / 115 / 移动 139，暂不支持直写 ${targetDriveType.value}；如需写入夸克 / UC 等其他网盘，请将源和目标两端都改为 OpenList 并指向挂载路径。`,
      showOpenListAction: !props.openlistConfigured,
    }
  }
  if ((s === 'openlist' || t === 'openlist') && !props.openlistConfigured) {
    return {
      level: 'info',
      text: '当前尚未配置 OpenList 服务地址，选择 OpenList 路径前请先完成配置。',
      showOpenListAction: true,
    }
  }
  return null
})

const combinationError = computed(() => {
  if (sourceRestrictionText.value) return sourceRestrictionText.value
  if (!targetType.value) return '请选择与当前源类型兼容的同步目标'
  if (comboWarning.value?.level === 'warn') return comboWarning.value.text
  if (sourceType.value === 'netdisk' && !availableAccounts.value.some(a => a.id === sourceAccountId.value)) {
    return '请选择可用的源网盘账号'
  }
  if (targetType.value === 'netdisk' && !isNativeWriteSupported(targetDriveType.value)) {
    return '请选择支持原生直写的目标网盘账号'
  }
  return ''
})

function ensureSupportedTarget() {
  if (targetType.value && isTargetTypeUnsupported(targetType.value)) {
    targetType.value = ''
    targetAccountId.value = null
    targetPath.value = '/'
  } else if (targetType.value === 'netdisk' && targetAccountId.value != null &&
    accountsData.value && !isNativeWriteSupported(targetDriveType.value)) {
    targetAccountId.value = null
    targetPath.value = '/'
  }
}
watch([sourceType, sourceAccountId, targetType, targetAccountId, availableAccounts], ensureSupportedTarget)

function resetForm() {
  name.value = ''
  enabled.value = true
  sourceType.value = 'netdisk'
  sourceAccountId.value = null
  sourcePath.value = '/'
  targetType.value = 'netdisk'
  targetAccountId.value = null
  targetPath.value = '/'
  mode.value = 'one_way'
  overwrite.value = false
  deleteExtras.value = false
  forceRefresh.value = false
  autoWash.value = true
  deleteSourceAfterSync.value = false
  fakeExt.value = ''
  forceWashMd5.value = false
  concurrency.value = 4
  requestIntervalSeconds.value = 0
  openlistCopyBatchSize.value = 200
  dramaTaskUids.value = []
}

function fillFromTask(task: SyncTaskItem) {
  name.value = task.name
  enabled.value = task.enabled
  sourceType.value = task.source.type
  sourceAccountId.value = task.source.account_id ?? null
  sourcePath.value = task.source.path
  targetType.value = task.target.type
  targetAccountId.value = task.target.account_id ?? null
  targetPath.value = task.target.path
  mode.value = task.mode
  overwrite.value = task.strategy.overwrite
  deleteExtras.value = task.strategy.one_way_delete_extras
  forceRefresh.value = task.strategy.force_refresh
  autoWash.value = task.strategy.auto_wash ?? true
  deleteSourceAfterSync.value = Boolean(task.strategy.delete_source_after_sync)
  fakeExt.value = String(task.strategy.fake_ext || '')
  forceWashMd5.value = Boolean(task.strategy.force_wash_md5)
  concurrency.value = task.strategy.concurrency
  requestIntervalSeconds.value = task.strategy.request_interval_seconds
  openlistCopyBatchSize.value = task.strategy.openlist_copy_batch_size
  const rawDramaUids = [...(task.drama_task_uids ?? [])]
  dramaTaskUids.value = dramaTasksLoaded.value
    ? rawDramaUids.filter((uid) => validDramaUidSet.value.has(uid))
    : rawDramaUids
}

watch(
  () => props.open,
  (val) => {
    if (val) {
      if (props.editTask) {
        fillFromTask(props.editTask)
      } else {
        resetForm()
      }
      ensureSupportedTarget()
      ensureSupportedMode()
      initialForm.value = JSON.stringify(form)
    }
  },
  { immediate: true },
)

watch(isDirty, (dirty, _, onCleanup) => {
  if (!dirty || typeof window === 'undefined') return
  const beforeUnload = (event: BeforeUnloadEvent) => {
    event.preventDefault()
    event.returnValue = ''
  }
  window.addEventListener('beforeunload', beforeUnload)
  onCleanup(() => window.removeEventListener('beforeunload', beforeUnload))
}, { flush: 'sync' })

function buildPayload(target: SyncEndpointType) {
  ensureSupportedMode()
  return {
    name: name.value.trim(),
    enabled: enabled.value,
    source: {
      type: sourceType.value,
      path: sourcePath.value,
      account_id: sourceType.value === 'netdisk' ? sourceAccountId.value : undefined,
    },
    target: {
      type: target,
      path: targetPath.value,
      account_id: target === 'netdisk' ? targetAccountId.value : undefined,
    },
    mode: mode.value,
    strategy: {
      overwrite: overwrite.value,
      one_way_delete_extras: deleteExtras.value,
      force_refresh: forceRefresh.value,
      concurrency: concurrency.value,
      request_interval_seconds: requestIntervalSeconds.value,
      openlist_copy_batch_size: openlistCopyBatchSize.value,
      auto_wash: autoWash.value,
      delete_source_after_sync: mode.value === 'one_way' ? deleteSourceAfterSync.value : false,
      fake_ext: fakeExt.value.trim(),
      force_wash_md5: forceWashMd5.value,
    },
    drama_task_uids: dramaTasksLoaded.value
      ? dramaTaskUids.value.filter((uid) => validDramaUidSet.value.has(uid))
      : [...dramaTaskUids.value],
  }
}

function handleSubmit() {
  if (!targetType.value || combinationError.value) {
    toast.error(combinationError.value)
    return
  }
  if (!name.value.trim() || isPending.value) return
  const payload = buildPayload(targetType.value)
  if (isEditing.value && props.editTask) {
    updateMutation.mutate(
      { syncTaskId: props.editTask.id, payload },
      {
        onSuccess: () => {
          toast.success('同步任务已更新')
          emit('close')
        },
        onError: (err: any) => {
          toast.error('更新失败', { description: extractErrorMessage(err, '未知错误') })
        },
      },
    )
  } else {
    createMutation.mutate(payload, {
      onSuccess: () => {
        toast.success('同步任务已创建')
        resetForm()
        emit('close')
      },
      onError: (err: any) => {
        toast.error('创建失败', { description: extractErrorMessage(err, '未知错误') })
      },
    })
  }
}

const isPending = computed(() => createMutation.isPending.value || updateMutation.isPending.value)

let confirmingClose = false
async function confirmDiscard(leaving: boolean) {
  if (confirmingClose) return false
  confirmingClose = true
  try {
    return await confirm({
      title: leaving
        ? (isEditing.value ? '放弃未保存的同步任务修改？' : '放弃未保存的新建同步配置？')
        : '同步任务还没保存',
      description: leaving ? '离开后，本次填写的内容将丢失。' : '关闭后会丢失这次修改，确定关闭吗？',
      confirmText: leaving ? '放弃并离开' : '放弃修改',
      cancelText: '继续编辑',
      variant: 'destructive',
    })
  } finally {
    confirmingClose = false
  }
}

async function handleClose() {
  if (isDirty.value && !await confirmDiscard(false)) return
  emit('close')
}

defineExpose({ isDirty, confirmDiscard })

function toggleDramaTask(uid: string) {
  const idx = dramaTaskUids.value.indexOf(uid)
  if (idx >= 0) {
    dramaTaskUids.value.splice(idx, 1)
  } else {
    dramaTaskUids.value.push(uid)
  }
}

// ===== Path Browser =====
const pathPicker = reactive({
  visible: false,
  loading: false,
  endpoint: '' as 'source' | 'target',
  endpointType: '' as 'local' | 'netdisk' | 'openlist',
  accountId: null as number | null,
  accountName: '',
  currentPath: '/',
  paths: [] as Array<{ name: string; fid?: string; path?: string }>,
  items: [] as Array<{ name: string; is_dir: boolean; size?: number | null; updated_at?: any; fid?: string; path?: string }>,
  error: '',
})

function getAccountName(accountId: number | null): string {
  if (!accountId) return ''
  const acc = availableAccounts.value.find((a) => a.id === accountId)
  return acc?.name || ''
}

async function openPathPicker(endpoint: 'source' | 'target') {
  const type = endpoint === 'source' ? sourceType.value : targetType.value
  const accountId = endpoint === 'source' ? sourceAccountId.value : targetAccountId.value

  if (!type) return
  if (endpoint === 'source' && sourceRestrictionText.value) {
    toast.info(sourceRestrictionText.value)
    return
  }
  if (type === 'netdisk' && !accountId) {
    toast.error('请先选择网盘账号')
    return
  }

  pathPicker.endpoint = endpoint
  pathPicker.endpointType = type
  pathPicker.accountId = type === 'netdisk' ? accountId : null
  pathPicker.accountName = type === 'netdisk' ? getAccountName(accountId) : ''
  pathPicker.currentPath = (endpoint === 'source' ? sourcePath.value : targetPath.value) || '/'
  pathPicker.visible = true
  pathPicker.error = ''
  await refreshPicker()
}

async function refreshPicker() {
  pathPicker.loading = true
  pathPicker.error = ''
  try {
    if (pathPicker.endpointType === 'local') {
      const res = await browseLocalSync({ path: pathPicker.currentPath, max_items: 500 })
      pathPicker.currentPath = res.dir_path || pathPicker.currentPath
      pathPicker.items = res.items || []
      pathPicker.paths = res.paths || []
    } else if (pathPicker.endpointType === 'netdisk') {
      if (!pathPicker.accountId) {
        throw new Error('请先选择网盘账号')
      }
      const res = await browseDriveAccountFiles(pathPicker.accountId, pathPicker.currentPath)
      const normPath = res.path || pathPicker.currentPath || '/'
      pathPicker.currentPath = normPath
      pathPicker.items = res.items || []
      const segs = normPath.split('/').filter(Boolean)
      pathPicker.paths = segs.map((seg, idx) => ({
        name: seg,
        path: '/' + segs.slice(0, idx + 1).join('/'),
      }))
    } else if (pathPicker.endpointType === 'openlist') {
      const res = await browseOpenList({ path: pathPicker.currentPath, max_items: 500 })
      pathPicker.currentPath = res.dir_path || pathPicker.currentPath
      pathPicker.items = res.items || []
      pathPicker.paths = res.paths || []
    }
  } catch (e: any) {
    pathPicker.error = e?.message || '浏览失败'
    pathPicker.items = []
    pathPicker.paths = []
  } finally {
    pathPicker.loading = false
  }
}

function pickerEnterDir(item: { name: string; path?: string }) {
  const newPath = item.path
    ? item.path
    : pathPicker.currentPath.endsWith('/')
      ? pathPicker.currentPath + item.name
      : pathPicker.currentPath + '/' + item.name
  pathPicker.currentPath = newPath
  refreshPicker()
}

function pickerGoUp() {
  const parts = pathPicker.currentPath.replace(/\/+$/, '').split('/')
  parts.pop()
  const parent = parts.join('/') || '/'
  pathPicker.currentPath = parent
  refreshPicker()
}

function pickerGoToBreadcrumb(index: number) {
  if (pathPicker.endpointType === 'local') {
    const parts = pathPicker.paths.slice(0, index + 1)
    const path = parts.map((p) => p.name).join('/') || '/'
    pathPicker.currentPath = path.startsWith('/') ? path : '/' + path
  } else {
    const parts = pathPicker.paths.slice(0, index + 1)
    pathPicker.currentPath = '/' + parts.map((p) => p.name).join('/')
  }
  refreshPicker()
}

function pickerConfirm(withTaskName: boolean) {
  let path = pathPicker.currentPath || '/'
  if (withTaskName && name.value.trim()) {
    path = `${path}/${name.value.trim()}`.replace(/\/+/g, '/')
  }
  if (pathPicker.endpoint === 'source') {
    sourcePath.value = path
  } else {
    targetPath.value = path
  }
  pathPicker.visible = false
}

function closePicker() {
  pathPicker.visible = false
}
</script>

<template>
  <!-- ===== Path Browser Modal ===== -->
  <BaseModal
    :open="pathPicker.visible"
    :title="`浏览${pathPicker.endpoint === 'source' ? '源' : '目标'}路径`"
    :subtitle="pathPicker.endpointType === 'local' ? '本地路径' : pathPicker.endpointType === 'netdisk' ? '原生网盘' : 'OpenList'"
    :icon="FolderOpen"
    width="max-w-[640px]"
    z-class="z-[90]"
    body-class="p-0 flex flex-col"
    @close="closePicker"
  >
    <!-- Breadcrumb & toolbar -->
    <div class="px-5 py-2 border-b border-[hsl(var(--border))] flex items-center gap-2 shrink-0">
      <button
        class="rounded p-1 hover:bg-[hsl(var(--accent))] text-[hsl(var(--muted-foreground))]"
        title="返回上级"
        @click="pickerGoUp"
      >
        <ArrowUp class="h-4 w-4" />
      </button>
      <button
        class="rounded p-1 hover:bg-[hsl(var(--accent))] text-[hsl(var(--muted-foreground))]"
        title="刷新"
        @click="refreshPicker"
      >
        <RefreshCw class="h-4 w-4" />
      </button>
      <div class="flex-1 flex items-center gap-0.5 overflow-x-auto text-xs text-[hsl(var(--muted-foreground))]">
        <button
          class="hover:text-[hsl(var(--foreground))] hover:underline shrink-0 px-1"
          @click="pathPicker.currentPath = '/'; refreshPicker()"
        >/</button>
        <template v-for="(seg, idx) in pathPicker.paths" :key="idx">
          <span class="shrink-0">/</span>
          <button
            class="hover:text-[hsl(var(--foreground))] hover:underline shrink-0 px-1 truncate max-w-[120px]"
            :title="seg.name"
            @click="pickerGoToBreadcrumb(idx)"
          >{{ seg.name }}</button>
        </template>
      </div>
    </div>

    <!-- Directory listing -->
    <div class="flex-1 overflow-y-auto px-5 py-3 min-h-[200px]">
      <div v-if="pathPicker.loading" class="flex items-center justify-center py-8">
        <Loader2 class="h-5 w-5 animate-spin text-[hsl(var(--muted-foreground))]" />
      </div>
      <div v-else-if="pathPicker.error" class="text-xs text-red-500 py-4 text-center">{{ pathPicker.error }}</div>
      <div v-else-if="pathPicker.items.length === 0" class="text-xs text-[hsl(var(--muted-foreground))] py-4 text-center">
        当前目录为空
      </div>
      <div v-else class="space-y-0.5">
        <div
          v-for="(item, idx) in pathPicker.items.filter(i => i.is_dir)"
          :key="'d-' + idx"
          class="flex items-center gap-2 px-2 py-2 rounded cursor-pointer hover:bg-[hsl(var(--accent))] text-sm"
          @click="pickerEnterDir(item)"
        >
          <Folder class="h-4 w-4 text-[hsl(var(--muted-foreground))] shrink-0" />
          <span class="truncate text-[hsl(var(--foreground))] flex-1">{{ item.name }}</span>
        </div>
        <div
          v-for="(item, idx) in pathPicker.items.filter(i => !i.is_dir)"
          :key="'f-' + idx"
          class="flex items-center gap-2 px-2 py-2 rounded text-sm opacity-60"
        >
          <FileText class="h-4 w-4 text-[hsl(var(--muted-foreground))] shrink-0" />
          <span class="truncate text-[hsl(var(--foreground))] flex-1">{{ item.name }}</span>
          <span v-if="item.size" class="text-xs text-[hsl(var(--muted-foreground))] shrink-0">
            {{ item.size > 1048576 ? (item.size / 1048576).toFixed(1) + ' MB' : item.size > 1024 ? (item.size / 1024).toFixed(1) + ' KB' : item.size + ' B' }}
          </span>
        </div>
      </div>
    </div>

    <template #footer>
      <div class="flex w-full flex-wrap items-center gap-2">
        <Button size="sm" @click="pickerConfirm(false)">使用当前文件夹</Button>
        <Button v-if="name.trim()" size="sm" variant="outline" @click="pickerConfirm(true)">
          当前文件夹/{{ name.trim() }}
        </Button>
        <div class="flex-1" />
        <span class="text-xs text-[hsl(var(--muted-foreground))] truncate max-w-[200px]" :title="pathPicker.currentPath">
          {{ pathPicker.currentPath }}
        </span>
      </div>
    </template>
  </BaseModal>

  <!-- ===== Main Dialog (BaseModal unified) ===== -->
  <BaseModal
    :open="open"
    :title="title"
    :icon="RefreshCw"
    width="max-w-[700px]"
    z-class="z-[80]"
    body-class="px-4 py-3.5 space-y-4 sm:px-5 sm:py-4"
    :dirty="isDirty"
    @blocked-close="handleClose"
    @close="handleClose"
  >
            <!-- 基础信息 -->
            <div class="space-y-4">
              <h3 class="text-sm font-semibold text-[hsl(var(--foreground))] border-b border-[hsl(var(--border))] pb-2">基础信息</h3>

              <div class="space-y-1.5">
                <label class="text-sm font-medium text-[hsl(var(--foreground))]">任务名称</label>
                <Input v-model="name" placeholder="输入任务名称" />
              </div>

              <div class="space-y-1.5">
                <label class="text-sm font-medium text-[hsl(var(--foreground))]">源类型</label>
                <select
                  v-model="sourceType"
                  class="flex h-10 w-full rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-3 py-2 text-sm text-[hsl(var(--foreground))]"
                >
                  <option value="local">本地路径</option>
                  <option value="netdisk">网盘</option>
                  <option value="openlist">OpenList</option>
                </select>
              </div>

              <div v-if="sourceType === 'netdisk'" class="space-y-1.5">
                <label class="text-sm font-medium text-[hsl(var(--foreground))]">源网盘账号</label>
                <select
                  v-model="sourceAccountId"
                  class="flex h-10 w-full rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-3 py-2 text-sm text-[hsl(var(--foreground))]"
                >
                  <option :value="null">请选择账号</option>
                  <option v-for="acc in availableAccounts" :key="acc.id" :value="acc.id" :disabled="!!sourceRestriction(acc)">
                    {{ acc.name }}（{{ sourceRestriction(acc) || driveTypeLabel(acc.drive_type) }}）
                  </option>
                </select>
                <p v-if="sourceRestrictionText" class="text-xs text-amber-700 dark:text-amber-300">{{ sourceRestrictionText }}</p>
              </div>

              <div class="space-y-1.5">
                <label class="text-sm font-medium text-[hsl(var(--foreground))]">源路径</label>
                <div class="flex gap-2">
                  <Input v-model="sourcePath" placeholder="输入源路径" class="flex-1" />
                  <Button variant="outline" size="sm" @click="openPathPicker('source')">
                    <FolderOpen class="h-4 w-4 mr-1" />
                    浏览
                  </Button>
                </div>
              </div>

              <div class="space-y-1.5">
                <label class="text-sm font-medium text-[hsl(var(--foreground))]">目标类型</label>
                <select
                  v-model="targetType"
                  class="flex h-10 w-full rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-3 py-2 text-sm text-[hsl(var(--foreground))]"
                >
                  <option value="" disabled>请选择目标类型</option>
                  <option value="local" :disabled="isTargetTypeUnsupported('local')">
                    {{ targetTypeOptionLabel('local') }}
                  </option>
                  <option value="netdisk" :disabled="isTargetTypeUnsupported('netdisk')">
                    {{ targetTypeOptionLabel('netdisk') }}
                  </option>
                  <option value="openlist" :disabled="isTargetTypeUnsupported('openlist')">
                    {{ targetTypeOptionLabel('openlist') }}
                  </option>
                </select>
              </div>

              <div v-if="targetType === 'netdisk'" class="space-y-1.5">
                <label class="text-sm font-medium text-[hsl(var(--foreground))]">目标网盘账号</label>
                <select
                  v-model="targetAccountId"
                  class="flex h-10 w-full rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-3 py-2 text-sm text-[hsl(var(--foreground))]"
                >
                  <option :value="null">请选择账号</option>
                  <option
                    v-for="acc in availableAccounts"
                    :key="acc.id"
                    :value="acc.id"
                    :disabled="!isNativeWriteSupported(acc.drive_type)"
                  >
                    {{ acc.name }} ({{ acc.drive_type }}){{ isNativeWriteSupported(acc.drive_type) ? '' : ' — 仅支持作源盘，直写请改用 OpenList' }}
                  </option>
                </select>
              </div>

              <div
                v-if="comboWarning"
                class="rounded-xl border px-3 py-2.5 text-xs leading-relaxed space-y-1.5"
                :class="
                  comboWarning.level === 'warn'
                    ? 'border-amber-500/40 bg-amber-500/10 text-amber-800 dark:text-amber-300'
                    : 'border-sky-500/35 bg-sky-500/10 text-sky-800 dark:text-sky-300'
                "
              >
                <p>{{ comboWarning.text }}</p>
                <button
                  v-if="comboWarning.showOpenListAction"
                  type="button"
                  class="inline-flex items-center gap-1 rounded-md bg-[hsl(var(--card))] px-2.5 py-1 text-[11px] font-semibold text-[hsl(var(--primary))] shadow-xs hover:opacity-90 cursor-pointer"
                  @click="emit('open-openlist')"
                >
                  立即配置 OpenList 地址 →
                </button>
              </div>

              <div class="space-y-1.5">
                <label class="text-sm font-medium text-[hsl(var(--foreground))]">目标路径</label>
                <div class="flex gap-2">
                  <Input v-model="targetPath" :disabled="!targetType" placeholder="输入目标路径" class="flex-1" />
                  <Button variant="outline" size="sm" :disabled="!targetType" @click="openPathPicker('target')">
                    <FolderOpen class="h-4 w-4 mr-1" />
                    浏览
                  </Button>
                </div>
              </div>

              <div class="space-y-1.5">
                <label class="text-sm font-medium text-[hsl(var(--foreground))]">同步模式</label>
                <select
                  v-model="mode"
                  class="flex h-10 w-full rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-3 py-2 text-sm text-[hsl(var(--foreground))]"
                >
                  <option value="one_way">单向同步</option>
                  <option value="two_way" :disabled="isNativeSync">双向同步</option>
                </select>
                <p v-if="isNativeSync" class="text-xs text-[hsl(var(--muted-foreground))]">网盘原生同步仅支持单向模式</p>
              </div>
            </div>

            <!-- 策略参数 -->
            <div class="space-y-4">
              <h3 class="text-sm font-semibold text-[hsl(var(--foreground))] border-b border-[hsl(var(--border))] pb-2">策略参数</h3>

              <label class="flex items-center gap-3 cursor-pointer">
                <input type="checkbox" v-model="overwrite" class="h-4 w-4 rounded border-[hsl(var(--border))]" />
                <span class="text-sm text-[hsl(var(--foreground))]">覆盖同名文件</span>
              </label>

              <label class="flex items-center gap-3 cursor-pointer">
                <input type="checkbox" v-model="deleteExtras" class="h-4 w-4 rounded border-[hsl(var(--border))]" />
                <span class="text-sm text-[hsl(var(--foreground))]">删除多余文件（单向模式）</span>
              </label>

              <label class="flex items-center gap-3 cursor-pointer">
                <input type="checkbox" v-model="forceRefresh" class="h-4 w-4 rounded border-[hsl(var(--border))]" />
                <span class="text-sm text-[hsl(var(--foreground))]">强制刷新</span>
              </label>

              <label v-if="mode === 'one_way'" class="flex items-start gap-3 cursor-pointer">
                <input type="checkbox" v-model="deleteSourceAfterSync" class="h-4 w-4 mt-0.5 rounded border-[hsl(var(--border))]" />
                <span class="text-sm text-[hsl(var(--foreground))]">
                  同步完成后删除源文件（仅单向模式）
                  <span class="block text-xs text-[hsl(var(--muted-foreground))]">安全保护：仅当单个文件确认上传/复制成功后，才将源文件移入源网盘回收站（或删除本地源文件）；跳过、失败或取消的文件绝不删源。</span>
                </span>
              </label>

              <div class="space-y-2 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.22)] p-3">
                <div class="text-xs font-semibold text-[hsl(var(--foreground))]">防和谐与洗码选项（可选）</div>
                <div class="space-y-1">
                  <label class="text-xs text-[hsl(var(--muted-foreground))]">视频目标追加假后缀名</label>
                  <select
                    v-model="fakeExt"
                    class="flex h-9 w-full rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 text-xs text-[hsl(var(--foreground))]"
                  >
                    <option value="">不修改原后缀（默认）</option>
                    <option value=".iso">追加 .iso 假后缀（如 Movie.mkv → Movie.mkv.iso）</option>
                    <option value=".bin">追加 .bin 假后缀（如 Movie.mkv → Movie.mkv.bin）</option>
                    <option value=".dat">追加 .dat 假后缀（如 Movie.mkv → Movie.mkv.dat）</option>
                  </select>
                  <p class="text-[11px] text-[hsl(var(--muted-foreground))]">仅对视频文件在目标端追加假后缀，保留原后缀名便于后续识别或还原。</p>
                </div>
                <label class="flex items-start gap-2.5 cursor-pointer pt-1">
                  <input type="checkbox" v-model="forceWashMd5" class="h-4 w-4 mt-0.5 rounded border-[hsl(var(--border))]" />
                  <span class="text-xs text-[hsl(var(--foreground))]">
                    强制洗码（改写视频 MD5 / SHA1）
                    <span class="block text-[11px] text-[hsl(var(--muted-foreground))]">原生跨盘同步上传视频时，在文件末尾追加 32 字节无害随机填充并跳过历史秒传哈希，避免因哈希命中被网盘和谐。</span>
                  </span>
                </label>
              </div>

              <label v-if="showAutoWash" class="flex items-start gap-3 cursor-pointer">
                <input type="checkbox" v-model="autoWash" class="h-4 w-4 mt-0.5 rounded border-[hsl(var(--border))]" />
                <span class="text-sm text-[hsl(var(--foreground))]">
                  自动洗码
                  <span class="block text-xs text-[hsl(var(--muted-foreground))]">仅移动云盘目标生效：上传后检测到文件被和谐时，自动洗码并上传。</span>
                </span>
              </label>

              <label class="flex items-center gap-3 cursor-pointer">
                <input type="checkbox" v-model="enabled" class="h-4 w-4 rounded border-[hsl(var(--border))]" />
                <span class="text-sm text-[hsl(var(--foreground))]">启用任务</span>
              </label>

              <div class="space-y-1.5">
                <label class="text-sm font-medium text-[hsl(var(--foreground))]">并发数</label>
                <Input v-model.number="concurrency" type="number" min="1" max="32" placeholder="4" />
              </div>

              <div class="space-y-1.5">
                <label class="text-sm font-medium text-[hsl(var(--foreground))]">请求间隔（秒）</label>
                <Input v-model.number="requestIntervalSeconds" type="number" min="0" max="5" step="0.1" placeholder="0" />
              </div>

              <div class="space-y-1.5">
                <label class="text-sm font-medium text-[hsl(var(--foreground))]">批量复制大小</label>
                <Input v-model.number="openlistCopyBatchSize" type="number" min="1" max="5000" placeholder="200" />
              </div>
            </div>

            <!-- 高级选项 -->
            <div class="space-y-4">
              <h3 class="text-sm font-semibold text-[hsl(var(--foreground))] border-b border-[hsl(var(--border))] pb-2">高级选项</h3>

              <div class="space-y-1.5">
                <div class="flex flex-wrap items-center justify-between gap-2">
                  <label class="text-sm font-medium text-[hsl(var(--foreground))]">关联追剧任务</label>
                  <button
                    v-if="dramaTaskUids.length > 0"
                    type="button"
                    class="text-xs font-medium text-rose-600 hover:text-rose-700 dark:text-rose-400 dark:hover:text-rose-300 cursor-pointer"
                    @click="clearDramaTasks"
                  >
                    清空全部（{{ dramaTaskUids.length }}）
                  </button>
                </div>
                <div class="max-h-40 overflow-y-auto rounded-md border border-[hsl(var(--border))] p-2 space-y-1">
                  <div v-if="!dramaTasks?.length && orphanDramaUids.length === 0" class="text-xs text-[hsl(var(--muted-foreground))] py-2 text-center">
                    暂无追剧任务
                  </div>
                  <div
                    v-for="orphanUid in orphanDramaUids"
                    :key="orphanUid"
                    class="flex items-center justify-between gap-2 rounded bg-rose-500/5 px-2 py-1"
                  >
                    <span class="flex items-center gap-1.5 min-w-0 text-xs text-[hsl(var(--foreground))]">
                      <span class="truncate font-mono">{{ orphanUid }}</span>
                      <span class="shrink-0 rounded bg-rose-500/15 px-1.5 py-0.5 text-[10px] font-medium text-rose-600 dark:text-rose-400">
                        已删除
                      </span>
                    </span>
                    <button
                      type="button"
                      class="rounded p-0.5 text-rose-600 hover:bg-rose-500/15 dark:text-rose-400 cursor-pointer"
                      title="移除（解绑）"
                      @click="removeDramaTask(orphanUid)"
                    >
                      <X class="h-3.5 w-3.5" />
                    </button>
                  </div>
                  <label
                    v-for="dt in dramaTasks"
                    :key="dt.task_uid"
                    class="flex items-center gap-2 rounded px-2 py-1 cursor-pointer hover:bg-[hsl(var(--muted))]"
                  >
                    <input
                      type="checkbox"
                      :checked="dramaTaskUids.includes(dt.task_uid)"
                      class="h-3.5 w-3.5 rounded border-[hsl(var(--border))]"
                      @change="toggleDramaTask(dt.task_uid)"
                    />
                    <span class="text-sm text-[hsl(var(--foreground))] truncate">{{ dt.taskname }}</span>
                  </label>
                </div>
              </div>
            </div>

    <template #footer>
      <Button variant="outline" size="sm" class="modal-btn rounded-xl" @click="handleClose">取消</Button>
      <Button
        variant="default"
        size="sm"
        class="rounded-xl"
        :disabled="!name.trim() || !!combinationError || isPending"
        @click="handleSubmit"
      >
        {{ isPending ? '保存中...' : isEditing ? '保存修改' : '创建任务' }}
      </Button>
    </template>
  </BaseModal>
</template>

<style scoped>
.sync-sheet-enter-active,
.sync-sheet-leave-active {
  transition: opacity 0.2s ease;
}
.sync-sheet-enter-active > div:last-child,
.sync-sheet-leave-active > div:last-child {
  transition: transform 0.2s ease;
}
.sync-sheet-enter-from,
.sync-sheet-leave-to {
  opacity: 0;
}
.sync-sheet-enter-from > div:last-child,
.sync-sheet-leave-to > div:last-child {
  transform: translateX(100%);
}
</style>
