<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import {
  ArrowRight,
  BookOpen,
  ChevronDown,
  ChevronRight,
  ChevronUp,
  FolderOutput,
  RefreshCw,
  Save,
  Settings2,
  Trash2,
} from 'lucide-vue-next'
import { quickEnableStrmDeleteSync, type StrmDeleteSyncStatus } from '@/api/dl302'
import { useToast } from '@/composables/useToast'
import { DRIVE_ACCOUNT_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import { useAuthStore } from '@/stores/auth'
import { useDl302Context } from './useDl302State'

const props = defineProps<{
  expanded: boolean
  deleteSyncStatus: StrmDeleteSyncStatus | null
}>()

const emit = defineEmits<{
  (e: 'update:expanded', val: boolean): void
  (e: 'delete-sync-updated', status: StrmDeleteSyncStatus): void
  (e: 'refresh-delete-sync'): void
}>()

const { toast } = useToast()
const authStore = useAuthStore()
const canWriteDriveAccount = computed(() => authStore.permissions.includes(DRIVE_ACCOUNT_WRITE))

const {
  router,
  canWrite,
  configLoaded,
  form,
  strmSummary,
  savedStrmSnapshot,
  lastStrmSaveTriggeredRebuild,
  savingStrm,
  generatingStrm,
  enabledEmbyTargetCount,
  strmSyncJob,
  saveStrm,
  handleGenerateStrm,
} = useDl302Context()

const advancedOpen = ref(false)
const savingAll = ref(false)

// 115 外部实时删源本地编辑态 + 服务端基线（单一真相源：媒体库局部刷新复用 form.strm_auto_refresh_media）
const deleteSyncForm = reactive({
  enable_115_realtime: false,
  enable_115_delete_sync: false,
  interval_seconds: 30,
})
const savedDeleteSync = reactive({
  enable_115_realtime: false,
  enable_115_delete_sync: false,
  interval_seconds: 30,
  partial_115: false,
  initialized: false,
})
const deleteSyncForceApply = ref(false)
const canEditDeleteSync = computed(() => canWrite.value && canWriteDriveAccount.value)

function syncDeleteSyncFromStatus(st: StrmDeleteSyncStatus | null, forceResetForm = false) {
  if (!st) return
  const any115 = st.cloud115_accounts || []
  const cookie115 = any115.filter((a) => a.has_cookie)
  const rt = any115.some((a) => a.life_realtime_enabled)
  const ds = any115.some((a) => a.life_delete_sync_strm)
  const partial =
    cookie115.length > 1 &&
    rt &&
    (!cookie115.every((a) => a.life_realtime_enabled) ||
      (ds && !cookie115.every((a) => a.life_delete_sync_strm)))
  const firstInterval = any115.find((a) => a.life_realtime_interval_seconds)?.life_realtime_interval_seconds || 30
  const iv = Math.max(15, Math.min(120, Math.round(Number(firstInterval) || 30)))

  const keepLocalDraft = savedDeleteSync.initialized && !forceResetForm && isDeleteSyncDirty.value

  savedDeleteSync.enable_115_realtime = rt
  savedDeleteSync.enable_115_delete_sync = ds
  savedDeleteSync.interval_seconds = iv
  savedDeleteSync.partial_115 = partial
  savedDeleteSync.initialized = true

  if (!keepLocalDraft) {
    deleteSyncForm.enable_115_realtime = rt
    deleteSyncForm.enable_115_delete_sync = ds
    deleteSyncForm.interval_seconds = iv
    deleteSyncForceApply.value = false
  }
}

watch(
  () => props.deleteSyncStatus,
  (st) => {
    syncDeleteSyncFromStatus(st, false)
  },
  { immediate: true },
)

const has115Accounts = computed(() => (props.deleteSyncStatus?.cloud115_total || 0) > 0)

function handleToggle115Realtime(nextVal: boolean) {
  deleteSyncForm.enable_115_realtime = nextVal
  if (nextVal) {
    // 打开 115 外部实时感知时默认同步开启清理 .strm，避免二段遗漏
    deleteSyncForm.enable_115_delete_sync = true
  } else {
    deleteSyncForm.enable_115_delete_sync = false
    deleteSyncForceApply.value = false
  }
}

function alignAll115DeleteSync() {
  if (!canEditDeleteSync.value) return
  deleteSyncForm.enable_115_realtime = true
  deleteSyncForm.enable_115_delete_sync = true
  deleteSyncForceApply.value = true
}

type StrmStrategyKey = 'account' | 'flat' | 'auto'

const STRM_STRATEGY_OPTIONS: Array<{ key: StrmStrategyKey; label: string; shortLabel: string }> = [
  { key: 'account', label: '按账号分目录（推荐）', shortLabel: '按账号分目录' },
  { key: 'flat', label: '扁平合并', shortLabel: '扁平合并' },
  { key: 'auto', label: '跨盘自动', shortLabel: '跨盘自动' },
]

const strmStrategy = computed<StrmStrategyKey>(() => {
  if (form.strm_mode !== 'independent') return 'auto'
  return form.strm_layout === 'flat' ? 'flat' : 'account'
})

const savedStrmStrategy = computed<StrmStrategyKey>(() => {
  if (savedStrmSnapshot.strm_mode !== 'independent') return 'auto'
  return savedStrmSnapshot.strm_layout === 'flat' ? 'flat' : 'account'
})

const isStrategyDirty = computed(() => strmStrategy.value !== savedStrmStrategy.value)

function selectStrmStrategy(next: StrmStrategyKey) {
  if (!canWrite.value || !configLoaded.value || savingAll.value || savingStrm.value) return
  if (next === 'auto') {
    form.strm_mode = 'auto'
    if (savedStrmSnapshot.strm_mode === 'auto') {
      form.strm_layout = savedStrmSnapshot.strm_layout
    }
  } else {
    form.strm_mode = 'independent'
    form.strm_layout = next
  }
}

function cancelStrategyDraft() {
  form.strm_mode = savedStrmSnapshot.strm_mode
  form.strm_layout = savedStrmSnapshot.strm_layout
}

const strategyMeta = computed(() => {
  const rootDir = (form.strm_root_dir.trim() || '/strm').replace(/\/+$/, '') || '/strm'
  if (strmStrategy.value === 'account') {
    return {
      label: '按账号分目录',
      path: `${rootDir}/账号名/电影/片名.strm`,
      note: '多盘分目录互不覆盖，Emby 可切多版本，默认内置直链极速秒开',
    }
  }
  if (strmStrategy.value === 'flat') {
    return {
      label: '扁平合并',
      path: `${rootDir}/电影/片名.strm`,
      note: '多盘同名合并只留主力盘，目录简洁，默认内置直链极速秒开',
    }
  }
  return {
    label: '跨盘自动',
    path: `${rootDir}/电影/片名.strm`,
    note: '走 /dl/ 自动选盘（兼容旧版，不带文件 ID 锚点）',
  }
})

const effectiveMediaServerCount = computed(() => {
  if (props.deleteSyncStatus) return Number(props.deleteSyncStatus.media_servers_enabled_count || 0)
  return enabledEmbyTargetCount.value ?? 0
})

const effectiveMediaServerNames = computed(() => props.deleteSyncStatus?.media_server_names || [])

const isStrmRewriteDirty = computed(() => {
  const normRoot = form.strm_root_dir.trim() || '/strm'
  const savedRoot = savedStrmSnapshot.strm_root_dir.trim() || '/strm'
  const normPrefix = form.strm_prefix_url.trim()
  const savedPrefix = savedStrmSnapshot.strm_prefix_url.trim()
  const layoutChanged =
    form.strm_mode === 'independent' && form.strm_layout !== savedStrmSnapshot.strm_layout
  return (
    form.strm_mode !== savedStrmSnapshot.strm_mode
    || layoutChanged
    || normRoot !== savedRoot
    || normPrefix !== savedPrefix
    || Boolean(form.strm_include_cas_root_dir) !== Boolean(savedStrmSnapshot.strm_include_cas_root_dir)
    || form.strm_source_priority !== savedStrmSnapshot.strm_source_priority
  )
})

const isStrmConfigDirty = computed(() => {
  return (
    isStrmRewriteDirty.value
    || Boolean(form.strm_auto_refresh_media) !== Boolean(savedStrmSnapshot.strm_auto_refresh_media)
  )
})

const isDeleteSyncDirty = computed(() => {
  if (!has115Accounts.value || !savedDeleteSync.initialized || !canEditDeleteSync.value) return false
  if (deleteSyncForceApply.value) return true
  const curIv = Math.max(15, Math.min(120, Math.round(Number(deleteSyncForm.interval_seconds) || 30)))
  return (
    Boolean(deleteSyncForm.enable_115_realtime) !== Boolean(savedDeleteSync.enable_115_realtime)
    || Boolean(deleteSyncForm.enable_115_delete_sync) !== Boolean(savedDeleteSync.enable_115_delete_sync)
    || (deleteSyncForm.enable_115_realtime && curIv !== savedDeleteSync.interval_seconds)
  )
})

const hasAnyUnsavedChanges = computed(() => isStrmConfigDirty.value || isDeleteSyncDirty.value)

const willTriggerRewriteOnSave = computed(() => Boolean(form.strm_prefix_url.trim()) && isStrmRewriteDirty.value)

const strmAutoBadge = computed(() => {
  if (Number(strmSummary.path_ready_account_count || 0) <= 0) {
    return {
      state: 'missing_path' as const,
      label: '待配置扫描路径',
      title: '尚未给网盘账号配置 STRM 扫描路径，点击前往「网盘账号」配置',
      badgeClass: 'bg-amber-500/15 text-amber-700 dark:text-amber-300 hover:bg-amber-500/22 cursor-pointer',
      dotClass: 'bg-amber-500',
    }
  }
  if (!strmSummary.prefix_ready && Number(strmSummary.generated_file_count || 0) <= 0) {
    return {
      state: 'pending_sync' as const,
      label: 'STRM 待同步',
      title: '扫描路径已就绪，点击下方「全量同步」将自动补全访问前缀并首次建库',
      badgeClass: 'bg-sky-500/15 text-sky-700 dark:text-sky-300',
      dotClass: 'bg-sky-500',
    }
  }
  return {
    state: 'ready' as const,
    label: 'STRM 就绪',
    title: 'STRM 自动生成与增量联动已就绪（无需手动开关）',
    badgeClass: 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300',
    dotClass: 'bg-emerald-500',
  }
})

const saveButtonLabel = computed(() => {
  if (savingAll.value || savingStrm.value) return '保存中...'
  return willTriggerRewriteOnSave.value ? '保存并重写 .strm' : '保存配置'
})

const advancedSummaryLabel = computed(() => {
  const prioText = form.strm_source_priority === 'cas_first' ? 'CAS 优先' : '视频优先'
  const casText = form.strm_include_cas_root_dir ? 'CAS 开' : 'CAS 关'
  return `${prioText} · ${casText}`
})

const prefixDisplayShort = computed(() => {
  const raw = form.strm_prefix_url.trim()
  if (!raw) return '未设置前缀'
  return raw.replace(/^https?:\/\//i, '')
})

function goDrivesPage() {
  void router.push('/drives')
}

async function handleSaveAll() {
  if (!canWrite.value || savingAll.value || savingStrm.value) return
  savingAll.value = true
  try {
    const needStrmSave = isStrmConfigDirty.value || !isDeleteSyncDirty.value
    const needDeleteSyncSave = isDeleteSyncDirty.value

    let strmOk = true
    if (needStrmSave) {
      // 同时保存两路时静默子提示，最终合成一条精准提示
      strmOk = await saveStrm({ silent: needDeleteSyncSave })
      if (!strmOk) return
    }

    if (needDeleteSyncSave && canEditDeleteSync.value) {
      const iv = Math.max(15, Math.min(120, Math.round(Number(deleteSyncForm.interval_seconds) || 30)))
      const res = await quickEnableStrmDeleteSync({
        enable_115_realtime: Boolean(deleteSyncForm.enable_115_realtime),
        enable_115_delete_sync: Boolean(deleteSyncForm.enable_115_realtime && deleteSyncForm.enable_115_delete_sync),
        interval_seconds: iv,
        enable_auto_refresh_media: Boolean(form.strm_auto_refresh_media),
      })
      deleteSyncForceApply.value = false
      if (res.status) {
        syncDeleteSyncFromStatus(res.status, true)
        emit('delete-sync-updated', res.status)
      } else {
        emit('refresh-delete-sync')
      }
      if (needStrmSave && lastStrmSaveTriggeredRebuild.value) {
        toast.info('配置已保存（含 115 实时删源联动），正在后台 0-API 重写存量 .strm', {
          description: '无需重新请求网盘接口，可在当前页查看实时进度。',
        })
      } else {
        toast.success(needStrmSave ? 'STRM 与 115 实时删源配置已保存' : (res.message || '115 实时删源联动已更新'))
      }
    } else if (needStrmSave) {
      // 同步刷新删源状态条中的媒体库局部刷新状态
      emit('refresh-delete-sync')
    }
  } catch (e) {
    toast.error(extractErrorMessage(e, '保存配置失败'))
  } finally {
    savingAll.value = false
  }
}

function expandCard() {
  if (!props.expanded) {
    emit('update:expanded', true)
  }
}

function toggleExpanded() {
  emit('update:expanded', !props.expanded)
}

function goMediaTargets() {
  void router.push({ path: '/settings', query: { section: 'media_library', sub: 'targets' } })
}
</script>

<template>
  <div
    class="rounded-2xl border bg-[hsl(var(--card))] shadow-2xs overflow-hidden transition-colors"
    :class="strmAutoBadge.state === 'missing_path' ? 'border-amber-500/40' : 'border-[hsl(var(--border))]'"
  >
    <!-- 行 1：自动派生 STRM 状态胶囊 + 精简状态指标 + 展开/收起 -->
    <div
      class="flex flex-wrap items-center justify-between gap-2.5 px-4 py-3"
      :class="strmAutoBadge.state === 'missing_path' ? 'bg-amber-500/[0.04]' : ''"
    >
      <div class="flex flex-wrap items-center gap-1.5 text-xs min-w-0">
        <button
          v-if="strmAutoBadge.state === 'missing_path'"
          type="button"
          class="inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 font-semibold transition"
          :class="strmAutoBadge.badgeClass"
          :title="strmAutoBadge.title"
          @click="goDrivesPage"
        >
          <span class="h-1.5 w-1.5 rounded-full" :class="strmAutoBadge.dotClass" />
          {{ strmAutoBadge.label }}
        </button>
        <span
          v-else
          class="inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 font-semibold"
          :class="strmAutoBadge.badgeClass"
          :title="strmAutoBadge.title"
        >
          <span class="h-1.5 w-1.5 rounded-full" :class="strmAutoBadge.dotClass" />
          {{ strmAutoBadge.label }}
        </span>

        <span class="rounded-full bg-[hsl(var(--muted)/0.75)] px-2 py-0.5 text-[11px] text-[hsl(var(--muted-foreground))] tabular-nums">
          账号 <strong class="text-[hsl(var(--foreground))]">{{ strmSummary.path_ready_account_count }}</strong>/{{ strmSummary.source_account_count }}
        </span>
        <span class="rounded-full bg-[hsl(var(--muted)/0.75)] px-2 py-0.5 text-[11px] text-[hsl(var(--muted-foreground))] tabular-nums">
          <strong class="text-[hsl(var(--foreground))]">{{ strmSummary.generated_file_count }}</strong> 个 .strm
        </span>

        <button
          type="button"
          class="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] transition hover:opacity-85 cursor-pointer"
          :class="
            form.strm_auto_refresh_media
              ? effectiveMediaServerCount > 0
                ? 'bg-violet-500/12 text-violet-700 dark:text-violet-300 font-medium'
                : 'bg-amber-500/12 text-amber-700 dark:text-amber-300 font-medium'
              : 'bg-[hsl(var(--muted)/0.75)] text-[hsl(var(--muted-foreground))]'
          "
          title="点击展开修改媒体库局部刷新设置"
          @click="expandCard"
        >
          <span>
            Emby 刷新：{{
              form.strm_auto_refresh_media
                ? effectiveMediaServerCount > 0
                  ? `${effectiveMediaServerCount}台`
                  : '待配库'
                : '关'
            }}
          </span>
        </button>

        <button
          v-if="has115Accounts && deleteSyncStatus"
          type="button"
          class="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] transition hover:opacity-85 cursor-pointer tabular-nums"
          :class="
            deleteSyncStatus.cloud115_ready >= deleteSyncStatus.cloud115_total
              ? 'bg-emerald-500/12 text-emerald-700 dark:text-emerald-300 font-medium'
              : deleteSyncStatus.cloud115_ready > 0
                ? 'bg-sky-500/12 text-sky-700 dark:text-sky-300 font-medium'
                : 'bg-[hsl(var(--muted)/0.75)] text-[hsl(var(--muted-foreground))]'
          "
          title="点击展开配置 115 外部实时删源"
          @click="expandCard"
        >
          <Trash2 class="h-3 w-3 shrink-0" />
          <span>115删源 {{ deleteSyncStatus.cloud115_ready }}/{{ deleteSyncStatus.cloud115_total }}</span>
        </button>

        <button
          type="button"
          class="hidden xl:inline-flex items-center gap-1 rounded-full px-2 py-0.5 font-mono text-[10.5px] transition hover:opacity-85 cursor-pointer max-w-[220px]"
          :class="
            strmSummary.prefix_ready
              ? 'bg-[hsl(var(--muted)/0.75)] text-[hsl(var(--muted-foreground))]'
              : 'bg-amber-500/12 text-amber-700 dark:text-amber-300'
          "
          :title="`${form.strm_prefix_url || '未设置前缀'} → ${form.strm_root_dir || '/strm'}`"
          @click="expandCard"
        >
          <span class="truncate">{{ prefixDisplayShort }} → {{ form.strm_root_dir || '/strm' }}</span>
        </button>

        <span
          v-if="hasAnyUnsavedChanges && expanded"
          class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[10.5px] font-semibold text-amber-700 dark:text-amber-300"
        >
          有未保存修改
        </span>
      </div>

      <Button
        size="sm"
        variant="outline"
        class="h-8 px-3 text-xs shrink-0"
        @click="toggleExpanded"
      >
        <Settings2 class="mr-1.5 h-3.5 w-3.5" />
        <span>{{ expanded ? '收起配置' : '展开配置' }}</span>
        <ChevronUp v-if="expanded" class="ml-1 h-3.5 w-3.5" />
        <ChevronDown v-else class="ml-1 h-3.5 w-3.5" />
      </Button>
    </div>

    <!-- 行 2：首屏常驻「STRM 生成方式」3 选 1 + 实时路径示例 + 收起态防手滑内联确认条 -->
    <div
      class="border-t border-[hsl(var(--border)/0.65)] bg-[hsl(var(--muted)/0.16)] px-4 py-2.5 space-y-2 text-xs"
    >
      <div class="flex flex-wrap items-center justify-between gap-2.5">
        <div class="flex flex-wrap items-center gap-2 min-w-0">
          <span class="font-medium text-[hsl(var(--foreground))] shrink-0">生成方式</span>
          <div class="mp-tabs inline-flex max-w-full">
            <button
              v-for="opt in STRM_STRATEGY_OPTIONS"
              :key="opt.key"
              type="button"
              class="mp-tab px-2.5 py-1 text-[11.5px] whitespace-nowrap"
              :class="strmStrategy === opt.key ? 'mp-tab--active' : ''"
              :disabled="!canWrite || !configLoaded || savingAll || savingStrm"
              @click="selectStrmStrategy(opt.key)"
            >
              {{ opt.label }}
            </button>
          </div>
        </div>

        <div class="flex flex-wrap items-center gap-1.5 text-[11px] text-[hsl(var(--muted-foreground))] min-w-0">
          <code class="rounded-md bg-[hsl(var(--background)/0.75)] px-2 py-0.5 font-mono text-[10.5px] text-[hsl(var(--foreground))] border border-[hsl(var(--border)/0.65)] truncate max-w-full">
            {{ strategyMeta.path }}
          </code>
          <span class="truncate">{{ strategyMeta.note }}</span>
        </div>
      </div>

      <!-- 收起态切换方式时的防误触内联确认条（展开态直接复用底栏保存按钮，不重复） -->
      <div
        v-if="!expanded && isStrategyDirty"
        class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-[11.5px] text-amber-800 dark:text-amber-200"
      >
        <span>
          已切换生成方式为 <strong>{{ strategyMeta.label }}</strong>，确认后将{{ willTriggerRewriteOnSave ? '保存并在后台 0-API 重写存量 .strm' : '保存配置' }}。
        </span>
        <div class="flex items-center gap-1.5 shrink-0">
          <Button
            size="sm"
            class="h-7 px-2.5 text-[11px]"
            :disabled="!canWrite || !configLoaded || savingAll || savingStrm"
            @click="handleSaveAll"
          >
            <Save class="mr-1 h-3 w-3" />
            {{ savingAll || savingStrm ? '保存中...' : (willTriggerRewriteOnSave ? '应用并重写 .strm' : '应用修改') }}
          </Button>
          <Button
            size="sm"
            variant="ghost"
            class="h-7 px-2 text-[11px]"
            :disabled="savingAll || savingStrm"
            @click="cancelStrategyDraft"
          >
            取消
          </Button>
        </div>
      </div>
    </div>

    <!-- 展开态主体：核心开关 + 路径与前缀 + 低频 CAS 折叠 + 统一保存底栏 -->
    <div v-if="expanded" class="border-t border-[hsl(var(--border))] px-4 py-4 space-y-3.5 text-xs">
      <div
        v-if="strmSummary.path_ready_account_count === 0"
        class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-500/35 bg-amber-500/10 px-3 py-2 text-[11px] text-amber-800 dark:text-amber-200"
      >
        <span>尚未配置任何网盘的 STRM 扫描路径；配置好扫描路径后直接点击「全量同步」即可自动生成并启用后台增量联动（缺少源路径账号：{{ strmSummary.path_missing_account_count }}）。</span>
        <Button size="sm" variant="outline" class="h-6 px-2 text-[11px] shrink-0" @click="goDrivesPage">
          去配置扫描路径
          <ArrowRight class="ml-1 h-3 w-3" />
        </Button>
      </div>

      <!-- 核心开关 1：Emby / Jellyfin 局部刷新（全站单一真相来源） -->
      <div class="space-y-2 rounded-xl bg-[hsl(var(--muted)/0.38)] p-3">
        <div class="flex items-start justify-between gap-4">
          <div class="min-w-0">
            <div class="flex flex-wrap items-center gap-1.5 text-[13px] font-medium text-[hsl(var(--foreground))]">
              <span>STRM 变动后自动精准局部刷新 Emby / Jellyfin</span>
              <span class="rounded-full bg-violet-500/15 px-2 py-0.5 text-[10px] font-semibold text-violet-700 dark:text-violet-300">
                目录级局部刷库
              </span>
              <span
                v-if="effectiveMediaServerCount > 0"
                class="rounded-full bg-[hsl(var(--background)/0.75)] px-2 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]"
              >
                已启用 {{ effectiveMediaServerCount }} 台<template v-if="effectiveMediaServerNames.length">（{{ effectiveMediaServerNames.join('、') }}）</template>
              </span>
            </div>
            <p class="mt-1 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
              新增、移动或删除 .strm 后仅通知对应作品目录局部刷新（绝不触碰根目录防全库重扫）。站内「文件管理 / 回收站」删片全网盘天然 0 秒自动清理本地 .strm 与单版本空目录。
            </p>
          </div>
          <ToggleSwitch v-model="form.strm_auto_refresh_media" :disabled="!canWrite" />
        </div>
        <div
          v-if="form.strm_auto_refresh_media && effectiveMediaServerCount === 0"
          class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-[11px] text-amber-800 dark:text-amber-200"
        >
          <span>尚未启用任何 Emby / Jellyfin 媒体库目标，开启后暂不会生效。</span>
          <Button size="sm" variant="outline" class="h-6 px-2 text-[11px]" @click="goMediaTargets">
            去配置媒体库
            <ArrowRight class="ml-1 h-3 w-3" />
          </Button>
        </div>
      </div>

      <!-- 核心开关 3：115 外部实时删源（有 115 账号时展示） -->
      <div
        v-if="has115Accounts && deleteSyncStatus"
        class="space-y-2.5 rounded-xl bg-[hsl(var(--muted)/0.38)] p-3"
      >
        <div class="flex items-start justify-between gap-4">
          <div class="min-w-0">
            <div class="flex flex-wrap items-center gap-1.5 text-[13px] font-medium text-[hsl(var(--foreground))]">
              <span>115 外部实时删源联动</span>
              <span class="rounded-full bg-[hsl(var(--background)/0.75)] px-2 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))] tabular-nums">
                已就绪 {{ deleteSyncStatus.cloud115_ready }}/{{ deleteSyncStatus.cloud115_total }}
              </span>
              <button
                v-if="savedDeleteSync.partial_115 && canEditDeleteSync && !deleteSyncForceApply"
                type="button"
                class="rounded-full border border-amber-500/40 bg-amber-500/12 px-2 py-0.5 text-[10px] font-medium text-amber-700 transition hover:bg-amber-500/20 dark:text-amber-300 cursor-pointer"
                @click="alignAll115DeleteSync"
              >
                补齐其余 115 账号
              </button>
            </div>
            <p class="mt-1 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
              按 15–120 秒轮询 115 生活事件，感知在 115 手机/电脑端删片并自动清理本地 .strm 与单版本空目录（多版本保留目录）；平时仅在本站删片可保持关闭（0 额外轮询）。
            </p>
          </div>
          <ToggleSwitch
            :model-value="deleteSyncForm.enable_115_realtime"
            :disabled="!canEditDeleteSync || savingAll"
            @update:model-value="handleToggle115Realtime"
          />
        </div>

        <div
          v-if="deleteSyncForm.enable_115_realtime"
          class="flex flex-wrap items-center justify-between gap-3 border-t border-[hsl(var(--border)/0.55)] pt-2.5"
        >
          <label class="inline-flex items-center gap-2 text-[11px] text-[hsl(var(--foreground))] cursor-pointer select-none">
            <input
              v-model="deleteSyncForm.enable_115_delete_sync"
              type="checkbox"
              class="rounded"
              :disabled="!canEditDeleteSync || savingAll"
            />
            <span>同步清理本地 .strm 与单版本空目录</span>
          </label>
          <div class="flex items-center gap-1.5 text-[11px] text-[hsl(var(--muted-foreground))]">
            <span>轮询间隔（15–120 秒，推荐 30–60 秒）：</span>
            <Input
              v-model.number="deleteSyncForm.interval_seconds"
              type="number"
              min="15"
              max="120"
              class="h-7 w-20 text-xs"
              :disabled="!canEditDeleteSync || savingAll"
            />
            <span>秒</span>
          </div>
        </div>

        <div
          v-if="deleteSyncStatus.cloud115_accounts?.length"
          class="flex flex-wrap gap-1.5"
        >
          <span
            v-for="a in deleteSyncStatus.cloud115_accounts"
            :key="a.account_id"
            class="rounded-full px-2 py-0.5 text-[10.5px]"
            :class="
              a.ready
                ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                : a.has_cookie
                  ? 'bg-amber-500/15 text-amber-700 dark:text-amber-300'
                  : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'
            "
          >
            {{ a.name }} · {{ a.ready ? `${a.life_realtime_interval_seconds}s 实时中` : a.has_cookie ? '待开启' : '缺 Cookie' }}
          </span>
        </div>
      </div>

      <!-- 核心路径与前缀：STRM 生成目录 + 前缀 URL -->
      <div class="grid grid-cols-1 gap-3.5 sm:grid-cols-2">
        <div>
          <label class="mb-1.5 block text-xs font-medium text-[hsl(var(--foreground))]">STRM 生成目录</label>
          <Input v-model="form.strm_root_dir" placeholder="/strm" class="h-9 text-xs" :disabled="!canWrite" />
          <p class="mt-1 text-[11px] text-[hsl(var(--muted-foreground))] tabular-nums">
            容器路径（{{ strmSummary.root_exists ? '已存在' : '不存在' }}，{{ strmSummary.generated_dir_count }} 目录 / {{ strmSummary.generated_file_count }} 文件）
          </p>
        </div>

        <div>
          <label class="mb-1.5 block text-xs font-medium text-[hsl(var(--foreground))]">前缀 URL</label>
          <Input v-model="form.strm_prefix_url" placeholder="http://192.168.1.10:5116" class="h-9 text-xs" :disabled="!canWrite" />
          <p class="mt-1 text-[11px] text-[hsl(var(--muted-foreground))]">
            写进 .strm 的 302 回链地址（状态：{{ strmSummary.prefix_ready ? '已就绪' : '未就绪' }}）
          </p>
        </div>
      </div>

      <!-- 低频折叠：高级选项（CAS 灾备与源优先级） -->
      <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.16)] overflow-hidden">
        <button
          type="button"
          class="flex w-full items-center justify-between gap-2 px-3 py-2 text-left text-[11.5px] text-[hsl(var(--muted-foreground))] transition hover:bg-[hsl(var(--muted)/0.35)] hover:text-[hsl(var(--foreground))] cursor-pointer"
          @click="advancedOpen = !advancedOpen"
        >
          <div class="flex flex-wrap items-center gap-2">
            <span class="font-medium text-[hsl(var(--foreground))]">高级选项（CAS 灾备与源优先级）</span>
            <span class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10.5px] text-[hsl(var(--muted-foreground))]">
              {{ advancedSummaryLabel }}
            </span>
          </div>
          <ChevronDown v-if="advancedOpen" class="h-3.5 w-3.5 shrink-0" />
          <ChevronRight v-else class="h-3.5 w-3.5 shrink-0" />
        </button>

        <div v-if="advancedOpen" class="border-t border-[hsl(var(--border)/0.65)] px-3 py-3 space-y-3">
          <div>
            <label class="mb-1.5 block text-xs font-medium text-[hsl(var(--foreground))]">源优先级</label>
            <div class="mp-tabs inline-flex w-full sm:max-w-xs">
              <button
                type="button"
                class="mp-tab flex-1 justify-center py-1.5 text-xs"
                :class="form.strm_source_priority === 'video_first' ? 'mp-tab--active' : ''"
                :disabled="!canWrite"
                @click="form.strm_source_priority = 'video_first'"
              >
                视频优先
              </button>
              <button
                type="button"
                class="mp-tab flex-1 justify-center py-1.5 text-xs"
                :class="form.strm_source_priority === 'cas_first' ? 'mp-tab--active' : ''"
                :disabled="!canWrite"
                @click="form.strm_source_priority = 'cas_first'"
              >
                CAS 优先
              </button>
            </div>
            <p class="mt-1 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
              同路径同时存在普通视频与 <code>.cas</code> 灾备清单时优先使用的播放源。
            </p>
          </div>

          <div class="flex items-start justify-between gap-4 rounded-xl bg-[hsl(var(--background)/0.6)] p-2.5">
            <div class="min-w-0">
              <div class="text-xs font-medium text-[hsl(var(--foreground))]">包含 CAS 文件目录</div>
              <p class="mt-0.5 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                额外为跨盘秒传/灾备目录 <code>.cas</code> 生成 STRM；平时没用过跨盘灾备保持关闭即可。
              </p>
            </div>
            <ToggleSwitch v-model="form.strm_include_cas_root_dir" :disabled="!canWrite" />
          </div>
        </div>
      </div>

      <!-- 后台正在 0-API 重写提示条 -->
      <div
        v-if="strmSyncJob && strmSyncJob.mode === 'rebuild' && !strmSyncJob.finished"
        class="flex items-center justify-between gap-2 rounded-xl border border-sky-500/35 bg-sky-500/10 px-3 py-2 text-xs text-sky-700 dark:text-sky-300"
      >
        <span class="inline-flex items-center gap-1.5 font-medium">
          <RefreshCw class="h-3.5 w-3.5 animate-spin" />
          后台按本地缓存快速重写存量 .strm 中（{{ strmSyncJob.percent || 0 }}%）
        </span>
        <span class="tabular-nums text-[11px]">{{ strmSyncJob.write_done }} / {{ strmSyncJob.write_total }}</span>
      </div>

      <!-- 统一底栏 -->
      <div class="flex flex-wrap items-center justify-between gap-2 border-t border-[hsl(var(--border)/0.7)] pt-3">
        <div class="flex flex-wrap items-center gap-2">
          <Button
            size="sm"
            :disabled="!canWrite || !configLoaded || savingAll || savingStrm"
            @click="handleSaveAll"
          >
            <Save class="mr-1.5 h-3.5 w-3.5" />
            {{ saveButtonLabel }}
          </Button>
          <Button
            variant="outline"
            size="sm"
            :disabled="!canWrite || generatingStrm || savingAll"
            @click="handleGenerateStrm"
          >
            <FolderOutput class="mr-1.5 h-3.5 w-3.5" />
            {{ generatingStrm ? '重写中...' : '按本地缓存快速重写' }}
          </Button>
        </div>

        <div class="flex items-center gap-2">
          <a
            href="/docs#strm-settings"
            target="_blank"
            rel="noopener noreferrer"
            class="inline-flex items-center gap-1 rounded-full border border-[hsl(var(--border))] px-2.5 py-1 text-[11px] text-[hsl(var(--primary))] transition hover:bg-[hsl(var(--muted)/0.5)]"
          >
            <BookOpen class="h-3 w-3" />
            说明
          </a>
          <Button variant="ghost" size="sm" class="h-7 px-2.5 text-xs" @click="emit('update:expanded', false)">
            收起
          </Button>
        </div>
      </div>
    </div>
  </div>
</template>
