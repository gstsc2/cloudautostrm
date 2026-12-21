<script setup lang="ts">
import BaseModal from '@/components/ui/BaseModal.vue'
import { computed, defineAsyncComponent, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Card, CardHeader, CardTitle, CardDescription, CardContent } from '@/components/ui/card'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Skeleton } from '@/components/ui/skeleton'
import { Badge } from '@/components/ui/badge'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import {
  Activity,
  CalendarCheck,
  Clock,
  Download,
  FileText,
  HardDrive,
  Music,
  Network,
  Play,
  Puzzle,
  RefreshCw,
  Settings2,
  ShieldCheck,
  Sparkles,
  Trash2,
  Upload,
  X,
  Zap,
} from 'lucide-vue-next'
import PluginHubMarketAndAI from '@/components/business/settings/PluginHubMarketAndAI.vue'
import {
  useBuiltinExtensionModulesQuery,
  usePluginsQuery,
  useSyncPluginsQuery,
} from '@/hooks/queries/extensions'
import { useMutation, useQuery, useQueryClient } from '@tanstack/vue-query'
import {
  deleteCustomPlugin,
  downloadPluginTemplate,
  fetchCustomPluginLogs,
  fetchPluginUploadPolicy,
  refreshPlugins,
  refreshSyncPlugins,
  runScheduledPlugin,
  testCustomPlugin,
  toggleBuiltinExtensionModule,
  updatePlugin,
  updateSyncPlugin,
  uploadCustomPlugin,
  type BuiltinExtensionModuleItem,
  type BuiltinExtensionModuleKey,
  type PluginRuntimeLogsResult,
} from '@/api/extensions'
import { formatTime } from '@/lib/monitorOrganize'
import { useToast } from '@/composables/useToast'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { PLUGIN_READ, PLUGIN_WRITE, SYNC_READ, TASK_READ } from '@/constants/permissions'
import { useAuthStore } from '@/stores/auth'
import { PLUGIN_CATEGORIES, type PluginItem, type ConfigFieldItem, type PluginTriggerType } from '@/types/extensions'

const Dl302EdgeGatewayPanel = defineAsyncComponent(
  () => import('@/components/business/settings/dl302/Dl302EdgeGatewayPanel.vue'),
)
const SiteCheckinModalPanel = defineAsyncComponent(
  () => import('@/components/business/settings/system/SiteCheckinModalPanel.vue'),
)
const LibraryHealthSection = defineAsyncComponent(
  () => import('@/components/business/mediaTargets/LibraryHealthSection.vue'),
)
const OpenListSection = defineAsyncComponent(
  () => import('@/components/business/settings/system/OpenListSection.vue'),
)
const PtQbModalPanel = defineAsyncComponent(
  () => import('@/components/business/settings/ptQb/PtQbModalPanel.vue'),
)
const MusicStrmModalPanel = defineAsyncComponent(
  () => import('@/components/business/settings/musicStrm/MusicStrmModalPanel.vue'),
)

const route = useRoute()
const router = useRouter()
const viewMode = ref<'installed' | 'market'>('installed')
const selectedCategory = ref<string>('全部')
const uploadKind = ref<PluginTriggerType>('cas')
const aiModalOpen = ref(false)
const sourcesModalOpen = ref(false)
const queryClient = useQueryClient()
const auth = useAuthStore()
const canReadPlugin = computed(() => auth.permissions.includes(PLUGIN_READ))
const canWritePlugin = computed(() => auth.permissions.includes(PLUGIN_WRITE))
const canReadTask = computed(() => auth.permissions.includes(TASK_READ))
const canReadSync = computed(() => auth.permissions.includes(SYNC_READ))
const canReadBuiltinModules = computed(() => canReadTask.value || canReadSync.value)
const { toast } = useToast()
const { confirm: confirmDialog } = useConfirmDialog()

type BuiltinModalKey = Exclude<BuiltinExtensionModuleKey, 'openlist_bridge'>

const BUILTIN_MODAL_META: Record<
  BuiltinModalKey,
  { title: string; subtitle: string; width: string; icon: any; tone: string }
> = {
  pt_qb: {
    title: 'PT 下载与保种',
    subtitle: 'RSS / Torznab 搜种、PT 追剧订阅、qBittorrent 分类推种与同卷硬链保种管理',
    width: 'max-w-5xl',
    icon: Download,
    tone: 'bg-amber-500/14 text-amber-600 dark:text-amber-400',
  },
  music_strm: {
    title: '音乐流 STRM',
    subtitle: '从网盘创建独立音乐库，同步歌曲、歌词与专辑封面',
    width: 'max-w-4xl',
    icon: Music,
    tone: 'bg-rose-400/10 text-rose-600 dark:text-[#E5B869]',
  },
  edge_gateway: {
    title: '外部 302 边缘网关',
    subtitle: '配对与管理外部 strmedge 边缘节点、心跳与失效 Webhook',
    width: 'max-w-4xl',
    icon: Network,
    tone: 'bg-sky-500/12 text-sky-600 dark:text-sky-400',
  },
  site_checkin: {
    title: '站点每日自动签到',
    subtitle: '统一管理聚影、RE0 与 HDHive 多账号每日自动签到',
    width: 'max-w-3xl',
    icon: CalendarCheck,
    tone: 'bg-amber-500/12 text-amber-600 dark:text-amber-400',
  },
  library_health: {
    title: '媒体库健康巡检与周报',
    subtitle: '只读检查重复文件、低码率、无字幕、无封面与命名规范',
    width: 'max-w-5xl',
    icon: Activity,
    tone: 'bg-emerald-500/12 text-emerald-600 dark:text-emerald-400',
  },
  openlist_drive: {
    title: 'OpenList 海外与边缘网盘与播放兜底',
    subtitle: 'Pro 专享：海外与边缘网盘挂载，以及原生 302 失败时的只读播放兜底回退',
    width: 'max-w-3xl',
    icon: HardDrive,
    tone: 'bg-amber-500/14 text-amber-600 dark:text-[#E5B869]',
  },
}

function canReadBuiltinKey(key: BuiltinModalKey): boolean {
  if (key === 'music_strm') return canReadTask.value || canReadSync.value
  if (key === 'openlist_drive') return canReadSync.value || canReadTask.value
  return canReadTask.value
}

const { data: builtinModulesRaw } = useBuiltinExtensionModulesQuery(() => canReadBuiltinModules.value)
const builtinModules = computed<BuiltinExtensionModuleItem[]>(() => builtinModulesRaw.value || [])

interface BuiltinDisplayCard {
  key: BuiltinModalKey
  primary: BuiltinExtensionModuleItem
  displayName: string
  isPro: boolean
  isLicensed: boolean
}

const displayBuiltinCards = computed<BuiltinDisplayCard[]>(() => {
  const cards: BuiltinDisplayCard[] = []
  for (const mod of builtinModules.value) {
    if (mod.module_key === 'openlist_bridge') continue
    const isOpenList = mod.module_key === 'openlist_drive'
    cards.push({
      key: mod.module_key,
      primary: mod,
      displayName: isOpenList ? 'OpenList 海外与边缘网盘' : mod.name,
      isPro: Boolean(mod.pro_required ?? isOpenList),
      isLicensed: mod.licensed !== false,
    })
  }
  return cards
})

const enabledBuiltinCardCount = computed(
  () => displayBuiltinCards.value.filter((card) => card.primary.enabled).length,
)

function isProEnableLocked(card: BuiltinDisplayCard): boolean {
  return card.isPro && !card.isLicensed && !card.primary.enabled
}

const activeBuiltinKey = ref<BuiltinModalKey | null>(null)
const activeBuiltin = computed(() => builtinModules.value.find(item => item.module_key === activeBuiltinKey.value))
const badgeClass = 'inline-flex shrink-0 items-center rounded-full border border-[#E5B869]/45 bg-[#E5B869]/15 px-2 py-0.5 text-[11px] font-medium text-amber-800 dark:text-[#E5B869]'
const activeBuiltinMeta = computed(() =>
  activeBuiltinKey.value ? BUILTIN_MODAL_META[activeBuiltinKey.value] : null,
)
const activeBuiltinWidth = computed(() => activeBuiltinMeta.value?.width || 'max-w-3xl')

watch(
  () => route.query.builtin,
  (raw) => {
    openBuiltinModal(String(raw || '').trim())
  },
  { immediate: true },
)

function isBuiltinModalKey(key: string): key is BuiltinModalKey {
  return Object.hasOwn(BUILTIN_MODAL_META, key)
}

function openBuiltinModal(raw: string) {
  const key = raw === 'openlist_bridge' ? 'openlist_drive' : raw
  if (!isBuiltinModalKey(key) || !canReadBuiltinKey(key)) return
  activeBuiltinKey.value = key
}

function closeBuiltinModal() {
  activeBuiltinKey.value = null
  if (route.query.builtin) {
    const nextQuery = { ...route.query }
    delete nextQuery.builtin
    void router.replace({ path: route.path, query: nextQuery })
  }
}

const toggleBuiltinMutation = useMutation({
  mutationFn: ({ moduleKey, enabled }: { moduleKey: BuiltinExtensionModuleKey; enabled: boolean }) =>
    toggleBuiltinExtensionModule(moduleKey, enabled),
  onSuccess: (res) => {
    queryClient.invalidateQueries({ queryKey: ['builtin-extension-modules'] })
    if (res.module_key === 'openlist_drive') {
      queryClient.invalidateQueries({ queryKey: ['drive-types'] })
      queryClient.invalidateQueries({ queryKey: ['openlist-drive-plugin'] })
    }
    toast.success(`${res.name}已${res.enabled ? '启用' : '停用'}`)
  },
  onError: (err: any) => {
    const serverMsg = err?.response?.data?.message || err?.response?.data?.detail
    if (serverMsg) {
      toast.error(String(serverMsg))
      return
    }
    if (err?.response?.status === 403) {
      toast.error('该能力为 Pro 专享，请先激活授权')
      return
    }
    toast.error('切换内建扩展状态失败')
  },
})

function handleToggleBuiltin(mod: BuiltinExtensionModuleItem, nextVal: boolean) {
  if (!mod.can_write || toggleBuiltinMutation.isPending.value) return
  if (nextVal && Boolean(mod.pro_required) && mod.licensed === false) {
    toast.info('该能力为 Pro 专享，请先激活授权')
    return
  }
  toggleBuiltinMutation.mutate({ moduleKey: mod.module_key, enabled: nextVal })
}

const TRIGGER_META: Record<PluginTriggerType, { label: string; cls: string }> = {
  cas: { label: '追剧转存', cls: 'bg-sky-500/12 text-sky-700 dark:text-sky-300' },
  sync: { label: '跨盘同步', cls: 'bg-indigo-500/12 text-indigo-700 dark:text-indigo-300' },
  organize: { label: '整理入库', cls: 'bg-emerald-500/12 text-emerald-700 dark:text-emerald-300' },
  schedule: { label: '独立定时', cls: 'bg-amber-500/15 text-amber-700 dark:text-amber-300' },
}

function getTriggerType(plugin: PluginItem): PluginTriggerType {
  const t = plugin.trigger_type
  if (t === 'sync' || t === 'organize' || t === 'schedule') return t
  return 'cas'
}

function triggerLabel(plugin: PluginItem): string {
  const t = getTriggerType(plugin)
  if (t === 'schedule' && plugin.cron) {
    return `独立定时 · ${plugin.cron}`
  }
  return TRIGGER_META[t].label
}

function pluginBucket(plugin: PluginItem): 'cas' | 'sync' {
  return getTriggerType(plugin) === 'sync' ? 'sync' : 'cas'
}

function handleHubInstalled() {
  queryClient.invalidateQueries({ queryKey: ['plugins'] })
  queryClient.invalidateQueries({ queryKey: ['sync-plugins'] })
  viewMode.value = 'installed'
}

const { data: casPlugins, isLoading: casLoading } = usePluginsQuery(() => canReadPlugin.value)
const { data: syncPlugins, isLoading: syncLoading } = useSyncPluginsQuery(() => canReadPlugin.value)
const { data: uploadPolicy } = useQuery({
  queryKey: ['plugin-upload-policy'],
  queryFn: fetchPluginUploadPolicy,
  enabled: () => canReadPlugin.value,
  staleTime: 60_000,
})

function isLegacyMediaPlugin(plugin: PluginItem) {
  return plugin.source_type !== 'custom_py' && ['emby', 'plex'].includes(plugin.plugin_key)
}

const manualMediaPlugins = computed(() => (syncPlugins.value || [])
  .filter((p) => isLegacyMediaPlugin(p) && p.runtime_status === 'migration_needs_manual')
  .map((p) => p.plugin_key === 'emby' ? 'Emby' : 'Plex'))

const allPlugins = computed<PluginItem[]>(() => {
  const casList = (casPlugins.value || [])
    .filter((p) => {
      if (p.plugin_key !== 'openlist') return true
      return Boolean(p.enabled && p.config?.url && p.config?.storage_id)
    })
    .map((p) => ({
      ...p,
      trigger_type: (p.trigger_type || 'cas') as PluginTriggerType,
      category: p.category || '联动与工具',
    }))
  const syncList = (syncPlugins.value || []).filter((p) => !isLegacyMediaPlugin(p)).map((p) => ({
    ...p,
    trigger_type: 'sync' as PluginTriggerType,
    category: p.category || '联动与工具',
  }))
  return [...casList, ...syncList]
})

const categoryCounts = computed<Record<string, number>>(() => {
  const counts: Record<string, number> = { 全部: allPlugins.value.length }
  for (const c of PLUGIN_CATEGORIES) counts[c] = 0
  for (const p of allPlugins.value) {
    const cat = p.category || '联动与工具'
    counts[cat] = (counts[cat] || 0) + 1
  }
  return counts
})

const plugins = computed<PluginItem[]>(() => {
  if (selectedCategory.value === '全部') return allPlugins.value
  return allPlugins.value.filter((p) => (p.category || '联动与工具') === selectedCategory.value)
})
const isLoading = computed(() => casLoading.value || syncLoading.value)

function invalidateAllPlugins() {
  queryClient.invalidateQueries({ queryKey: ['plugins'] })
  queryClient.invalidateQueries({ queryKey: ['sync-plugins'] })
}

// --- Toggle mutation ---
const toggleMutation = useMutation({
  mutationFn: ({ plugin, enabled }: { plugin: PluginItem; enabled: boolean }) =>
    pluginBucket(plugin) === 'sync'
      ? updateSyncPlugin(plugin.plugin_key, { enabled })
      : updatePlugin(plugin.plugin_key, { enabled }),
  onSuccess: () => invalidateAllPlugins(),
})

// --- Refresh mutation ---
const refreshMutation = useMutation({
  mutationFn: async () => {
    await Promise.all([refreshPlugins(), refreshSyncPlugins()])
  },
  onSuccess: () => invalidateAllPlugins(),
})

// --- Config Sheet ---
const sheetOpen = ref(false)
const currentPlugin = ref<PluginItem | null>(null)
const configState = reactive({
  enabled: false,
  priority: 100,
  configData: {} as Record<string, any>,
  configText: '{}',
})

const configFields = computed<ConfigFieldItem[]>(() => currentPlugin.value?.config_fields || [])
const taskConfigFields = computed<ConfigFieldItem[]>(() => currentPlugin.value?.task_config_fields || [])
const useStructuredForm = computed(() => configFields.value.length > 0)

function openConfig(plugin: PluginItem) {
  currentPlugin.value = plugin
  configState.enabled = plugin.enabled
  configState.priority = plugin.priority
  configState.configData = JSON.parse(JSON.stringify(plugin.config || {}))
  configState.configText = JSON.stringify(plugin.config || {}, null, 2)
  sheetOpen.value = true
}

function closeSheet() {
  sheetOpen.value = false
}

const saveMutation = useMutation({
  mutationFn: (payload: { enabled: boolean; priority: number; config: Record<string, any> }) => {
    const plugin = currentPlugin.value!
    return pluginBucket(plugin) === 'sync'
      ? updateSyncPlugin(plugin.plugin_key, payload)
      : updatePlugin(plugin.plugin_key, payload)
  },
  onSuccess: () => {
    invalidateAllPlugins()
    sheetOpen.value = false
    toast.success('插件配置已保存')
  },
})

function submitConfig() {
  const config = useStructuredForm.value
    ? JSON.parse(JSON.stringify(configState.configData))
    : JSON.parse(configState.configText || '{}')
  saveMutation.mutate({
    enabled: configState.enabled,
    priority: configState.priority,
    config,
  })
}

function handleToggle(plugin: PluginItem) {
  toggleMutation.mutate({ plugin, enabled: !plugin.enabled })
}

// --- Priority inline edit ---
const editingPriority = ref<string | null>(null)
const priorityValue = ref(0)

function startEditPriority(plugin: PluginItem) {
  editingPriority.value = `${pluginBucket(plugin)}:${plugin.plugin_key}`
  priorityValue.value = plugin.priority
}

const priorityMutation = useMutation({
  mutationFn: ({ plugin, priority }: { plugin: PluginItem; priority: number }) =>
    pluginBucket(plugin) === 'sync'
      ? updateSyncPlugin(plugin.plugin_key, { priority })
      : updatePlugin(plugin.plugin_key, { priority }),
  onSuccess: () => {
    invalidateAllPlugins()
    editingPriority.value = null
  },
})

function savePriority(plugin: PluginItem) {
  priorityMutation.mutate({ plugin, priority: priorityValue.value })
}

function statusColor(status?: string | null) {
  const s = String(status || '').trim().toLowerCase()
  if (s === 'ok' || s === 'active') return 'default'
  if (s === 'error' || s === 'failed' || s === 'circuit_open') return 'destructive'
  return 'secondary'
}

function statusLabel(status?: string | null) {
  const s = String(status || '').trim().toLowerCase()
  const map: Record<string, string> = {
    active: '运行中',
    ok: '正常',
    inactive: '已停用',
    disabled: '已停用',
    loading: '加载中',
    discovered: '已就绪',
    circuit_open: '已自动熔断',
    error: '异常',
    failed: '异常',
    unknown: '未知',
  }
  return map[s] || String(status || '未知')
}

// --- Custom Plugin Upload / Template / Delete ---
const uploadOpen = ref(false)
const uploadFile = ref<File | null>(null)
const uploadOverwrite = ref(false)
const fileInputRef = ref<HTMLInputElement | null>(null)

function openUploadDialog() {
  uploadFile.value = null
  uploadOverwrite.value = false
  if (fileInputRef.value) fileInputRef.value.value = ''
  uploadOpen.value = true
}

function handleFileSelect(ev: Event) {
  const input = ev.target as HTMLInputElement
  const f = input.files?.[0] || null
  uploadFile.value = f
}

async function handleDownloadTemplate(kind: PluginTriggerType = uploadKind.value) {
  try {
    const { blob, filename } = await downloadPluginTemplate(kind)
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = filename
    document.body.appendChild(a)
    a.click()
    a.remove()
    URL.revokeObjectURL(url)
    toast.success(`已下载模板：${filename}`)
  } catch (err: any) {
    toast.error(err?.message || '模板下载失败')
  }
}

const uploadMutation = useMutation({
  mutationFn: async () => {
    if (!uploadFile.value) throw new Error('请先选择 .py 插件文件')
    return uploadCustomPlugin(uploadKind.value, uploadFile.value, uploadOverwrite.value)
  },
  onSuccess: (item) => {
    invalidateAllPlugins()
    uploadOpen.value = false
    uploadFile.value = null
    toast.success(`自定义插件 ${item.plugin_key} 已上传（默认禁用）`, {
      description: '请点击「配置」填写参数并确认无误后再手动启用。',
    })
  },
})

const deleteMutation = useMutation({
  mutationFn: (plugin: PluginItem) => deleteCustomPlugin(getTriggerType(plugin), plugin.plugin_key),
  onSuccess: (res) => {
    invalidateAllPlugins()
    toast.success(`已删除自定义插件：${res.plugin_key}`)
  },
})

async function handleDeleteCustom(plugin: PluginItem) {
  const ok = await confirmDialog({
    title: `确认删除自定义插件「${plugin.plugin_key}」`,
    description: '对应的 .py 插件文件与配置将被彻底移除，此操作不可撤销。',
    confirmText: '确认删除',
    variant: 'destructive',
  })
  if (!ok) return
  deleteMutation.mutate(plugin)
}

// --- v2.35.0 / v2.46.0: 自定义插件在线干跑测试、独立定时立即运行 & 最近运行日志 ---
const testingPluginKey = ref<string | null>(null)
const runningPluginKey = ref<string | null>(null)
const logsDialogOpen = ref(false)
const logsLoading = ref(false)
const logsPluginKey = ref('')
const logsData = ref<PluginRuntimeLogsResult | null>(null)

async function handleTestCustomPlugin(plugin: PluginItem) {
  testingPluginKey.value = plugin.plugin_key
  try {
    const res = await testCustomPlugin(getTriggerType(plugin), plugin.plugin_key)
    if (res.ok) {
      toast.success(res.message)
    } else {
      toast.error(res.message || '自定义插件试运行失败')
    }
    if (logsDialogOpen.value && logsPluginKey.value === plugin.plugin_key) {
      await openPluginLogs(plugin)
    }
  } catch {
    // 统一错误提示
  } finally {
    testingPluginKey.value = null
  }
}

async function handleRunScheduledPlugin(plugin: PluginItem) {
  runningPluginKey.value = plugin.plugin_key
  try {
    const res = await runScheduledPlugin(plugin.plugin_key)
    if (res.ok) {
      toast.success(res.message || '定时插件执行完成')
    } else {
      toast.error(res.message || '定时插件执行失败')
    }
    invalidateAllPlugins()
    if (logsDialogOpen.value && logsPluginKey.value === plugin.plugin_key) {
      await openPluginLogs(plugin)
    }
  } catch {
    // 统一错误提示
  } finally {
    runningPluginKey.value = null
  }
}

async function openPluginLogs(plugin: PluginItem) {
  logsPluginKey.value = plugin.plugin_key
  logsDialogOpen.value = true
  logsLoading.value = true
  try {
    logsData.value = await fetchCustomPluginLogs(getTriggerType(plugin), plugin.plugin_key)
  } catch {
    toast.error('获取插件运行日志失败')
  } finally {
    logsLoading.value = false
  }
}
</script>

<template>
  <div class="space-y-6">
    <!-- 第一层：官方内建低频扩展模块（即开即用卡片 + 居中毛玻璃 BaseModal 配置，零嵌套 Tab） -->
    <section v-if="displayBuiltinCards.length > 0" class="space-y-3">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 class="text-base font-semibold text-[hsl(var(--foreground))]">官方内建扩展模块</h2>
          <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
            低频进阶能力按需启用，已配置存量实例自动保持开启；点击右侧按钮可在弹窗内直接管理。
          </p>
        </div>
        <Badge variant="outline" class="text-[11px]">
          已启用 {{ enabledBuiltinCardCount }} / {{ displayBuiltinCards.length }}
        </Badge>
      </div>

      <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
        <div
          v-for="card in displayBuiltinCards"
          :key="card.key"
          class="flex flex-col justify-between gap-3 rounded-2xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--card))] p-4 shadow-xs transition hover:border-[hsl(var(--primary)/0.35)]"
        >
          <div class="flex items-start justify-between gap-3">
            <div class="flex min-w-0 items-start gap-3">
              <span
                class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl"
                :class="BUILTIN_MODAL_META[card.key]?.tone"
              >
                <component :is="BUILTIN_MODAL_META[card.key]?.icon || Puzzle" class="h-4.5 w-4.5" />
              </span>
              <div class="min-w-0">
                <div class="flex flex-wrap items-center gap-1.5">
                  <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">{{ card.displayName }}</h3>
                  <span v-if="card.primary.badge_label" :class="badgeClass">{{ card.primary.badge_label }}</span>
                  <Badge variant="outline" class="text-[10px]">{{ card.primary.category }}</Badge>
                  <Badge :variant="card.primary.enabled ? 'default' : 'outline'" class="text-[10px]">
                    {{ card.primary.enabled ? '已启用' : '未启用' }}
                  </Badge>
                </div>
                <p class="mt-1 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                  {{ card.key === 'openlist_drive'
                    ? '通过外部服务挂载海外与边缘网盘，并支持原生 302 失败时的只读播放兜底回退（Pro 专享）。'
                    : card.primary.description }}
                </p>
                <p
                  v-if="card.isPro && !card.isLicensed"
                  class="mt-1.5 text-[11px] font-medium text-amber-700 dark:text-[#E5B869]"
                >
                  该能力为 Pro 专享，请先激活授权
                </p>
              </div>
            </div>
            <div class="flex shrink-0 flex-col items-end gap-1.5">
              <span
                v-if="card.isPro"
                class="inline-flex items-center rounded-full border border-[#E5B869]/65 bg-[#E5B869]/18 px-2 py-0.5 text-[10px] font-semibold tracking-wide text-amber-800 dark:text-[#E5B869]"
              >
                Pro
              </span>
              <ToggleSwitch
                :model-value="card.primary.enabled"
                :disabled="!card.primary.can_write || toggleBuiltinMutation.isPending.value || isProEnableLocked(card)"
                :title="isProEnableLocked(card) ? '该能力为 Pro 专享，请先激活授权' : undefined"
                @update:model-value="(v: boolean) => handleToggleBuiltin(card.primary, v)"
              />
            </div>
          </div>

          <div class="space-y-2.5 border-t border-[hsl(var(--border)/0.55)] pt-2.5">
            <div class="flex items-center justify-between gap-2">
              <span class="text-[11px] text-[hsl(var(--muted-foreground))]">
                <template v-if="card.isPro && !card.isLicensed && !card.primary.enabled">
                  激活 Pro 授权后即可开启使用
                </template>
                <template v-else>
                  {{ card.primary.enabled ? '后台与配置入口已就绪' : '关闭时后台自动静音，可随时打开配置' }}
                </template>
              </span>
              <Button
                type="button"
                variant="outline"
                size="sm"
                class="h-7 rounded-full px-3 text-xs"
                @click="openBuiltinModal(card.primary.module_key)"
              >
                <Settings2 class="mr-1 h-3.5 w-3.5" />
                {{ card.key === 'openlist_drive' ? '管理与兜底配置' : card.primary.action_label }}
              </Button>
            </div>
          </div>
        </div>
      </div>
    </section>

    <!-- 第二/三层：自定义 Python 插件与官方精选配方市场（严格受 PLUGIN_READ 守卫，零 403） -->
    <div v-if="canReadPlugin" class="space-y-5">
      <div v-if="manualMediaPlugins.length" role="alert" class="rounded-lg border border-amber-500 bg-amber-500/10 p-4 text-sm">
        <strong>{{ manualMediaPlugins.join('、') }} 需要手动核对</strong>
        <p>旧同步插件已停用，原配置已保留。请前往「媒体库与刮削补全 → 媒体库目标」核对服务器地址和访问令牌，确认后再启用刷新。</p>
      </div>
    <div class="flex flex-wrap items-center justify-between gap-2.5">
      <div class="flex flex-wrap items-center gap-3">
        <div>
          <h2 class="text-base font-semibold text-[hsl(var(--foreground))]">自定义插件与扩展市场</h2>
          <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">支持追剧转存、跨盘同步、整理入库与定时触发 4 类扩展（基础推送请优先用「通知与交互」）</p>
        </div>
        <div class="inline-flex items-center gap-1 rounded-full bg-[hsl(var(--muted)/0.75)] p-1 text-xs">
          <button
            type="button"
            class="rounded-full px-3 py-1 font-medium transition cursor-pointer"
            :class="viewMode === 'installed' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
            @click="viewMode = 'installed'"
          >
            已安装
          </button>
          <button
            type="button"
            class="rounded-full px-3 py-1 font-medium transition cursor-pointer"
            :class="viewMode === 'market' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
            @click="viewMode = 'market'"
          >
            扩展市场
          </button>
        </div>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <Button
          v-if="canWritePlugin && uploadPolicy?.upload_enabled !== false"
          size="sm"
          class="bg-gradient-to-r from-amber-500 to-orange-500 text-white hover:from-amber-600 hover:to-orange-600 shadow-sm"
          @click="aiModalOpen = true"
        >
          <Sparkles class="mr-1 h-4 w-4" />
          AI 生成插件
        </Button>
        <template v-if="viewMode === 'installed'">
          <Button variant="outline" size="sm" @click="handleDownloadTemplate(uploadKind)">
            <Download class="mr-1 h-4 w-4" />
            下载模板
          </Button>
          <Button
            v-if="canWritePlugin && uploadPolicy?.upload_enabled !== false"
            variant="outline"
            size="sm"
            @click="openUploadDialog"
          >
            <Upload class="mr-1 h-4 w-4" />
            上传插件
          </Button>
          <Button v-if="canWritePlugin" variant="outline" size="sm" :disabled="refreshMutation.isPending.value" @click="refreshMutation.mutate()">
            <RefreshCw class="mr-1 h-4 w-4" :class="{ 'animate-spin': refreshMutation.isPending.value }" />
            扫描插件
          </Button>
        </template>
      </div>
    </div>

    <div class="space-y-4">
      <!-- 扩展市场 + GitHub 插件源 + AI 一句话生成弹窗 -->
      <PluginHubMarketAndAI
        v-model:ai-modal-open="aiModalOpen"
        v-model:sources-modal-open="sourcesModalOpen"
        kind="all"
        :show-market="viewMode === 'market'"
        @installed="handleHubInstalled"
      />

      <template v-if="viewMode === 'installed'">
      <!-- 6 大业务场景分类胶囊筛选 -->
      <div class="mb-4 flex flex-wrap items-center gap-1.5">
        <button
          v-for="cat in (['全部', ...PLUGIN_CATEGORIES] as const)"
          :key="cat"
          type="button"
          class="inline-flex items-center gap-1 rounded-full border px-3 py-1 text-xs font-medium transition-colors cursor-pointer"
          :class="selectedCategory === cat
            ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))] shadow-sm'
            : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
          @click="selectedCategory = cat"
        >
          <span>{{ cat }}</span>
          <span
            class="rounded-full px-1.5 py-0.2 text-[10px]"
            :class="selectedCategory === cat ? 'bg-white/20 text-white' : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'"
          >
            {{ categoryCounts[cat] ?? 0 }}
          </span>
        </button>
      </div>

      <!-- Loading -->
      <div v-if="isLoading" class="grid gap-4 sm:grid-cols-2">
        <Skeleton v-for="i in 4" :key="i" class="h-32 rounded-lg" />
      </div>

      <!-- Empty -->
      <div
        v-else-if="!plugins || plugins.length === 0"
        class="flex flex-col items-center justify-center rounded-2xl border border-dashed border-[hsl(var(--border))] py-14 text-center"
      >
        <div class="mb-3 flex h-12 w-12 items-center justify-center rounded-full bg-[hsl(var(--muted))]">
          <Puzzle class="h-6 w-6 text-[hsl(var(--muted-foreground))]" />
        </div>
        <p class="text-sm text-[hsl(var(--muted-foreground))]">
          {{ selectedCategory === '全部' ? '暂无已安装插件，可前往扩展市场一键安装或让 AI 一句话生成' : `「${selectedCategory}」分类下暂无已安装插件` }}
        </p>
      </div>

      <!-- Plugin grid -->
      <div v-else class="grid gap-4 sm:grid-cols-2">
        <Card
          v-for="plugin in plugins"
          :key="`${pluginBucket(plugin)}:${plugin.plugin_key}`"
          class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] shadow-sm"
        >
          <CardHeader class="pb-2">
            <div class="flex items-center justify-between gap-2">
              <div class="flex items-center gap-1.5 min-w-0 flex-wrap">
                <CardTitle class="text-sm font-medium truncate">{{ plugin.plugin_key }}</CardTitle>
                <Badge variant="secondary" class="text-[10px] shrink-0">
                  {{ plugin.category || '联动与工具' }}
                </Badge>
                <span
                  class="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[10px] font-medium shrink-0"
                  :class="TRIGGER_META[getTriggerType(plugin)].cls"
                >
                  <Clock v-if="getTriggerType(plugin) === 'schedule'" class="h-2.5 w-2.5" />
                  {{ triggerLabel(plugin) }}
                </span>
                <Badge v-if="plugin.source_type === 'custom_py'" variant="outline" class="text-[10px] shrink-0">
                  自定义
                </Badge>
              </div>
              <div class="flex items-center gap-1.5 shrink-0">
                <Badge v-if="plugin.runtime_status" :variant="statusColor(plugin.runtime_status)" class="text-[10px]">
                  {{ statusLabel(plugin.runtime_status) }}
                </Badge>
                <Badge :variant="plugin.enabled ? 'default' : 'secondary'">
                  {{ plugin.enabled ? '启用' : '禁用' }}
                </Badge>
              </div>
            </div>
            <CardDescription class="text-xs">
              {{ plugin.module_name }}{{ plugin.version ? ` · v${plugin.version}` : '' }}
            </CardDescription>
          </CardHeader>
          <CardContent>
            <div class="flex flex-wrap items-center justify-between gap-2">
              <!-- Priority -->
              <div class="flex items-center gap-1.5">
                <span class="text-xs text-[hsl(var(--muted-foreground))]">优先级:</span>
                <template v-if="editingPriority === `${pluginBucket(plugin)}:${plugin.plugin_key}`">
                  <Input
                    v-model="priorityValue"
                    type="number"
                    class="h-6 w-16 text-xs"
                    @keyup.enter="savePriority(plugin)"
                    @blur="savePriority(plugin)"
                  />
                </template>
                <button
                  v-else
                  class="text-xs font-mono text-[hsl(var(--foreground))]"
                  :class="canWritePlugin ? 'hover:underline cursor-pointer' : 'cursor-default'"
                  :disabled="!canWritePlugin"
                  @click="canWritePlugin && startEditPriority(plugin)"
                >
                  {{ plugin.priority }}
                </button>
              </div>
              <!-- Actions -->
              <div class="flex flex-wrap items-center gap-1">
                <Button
                  v-if="canWritePlugin && plugin.source_type === 'custom_py' && getTriggerType(plugin) === 'schedule'"
                  variant="ghost"
                  size="sm"
                  class="h-7 px-2 text-xs text-amber-600 dark:text-amber-400"
                  :disabled="runningPluginKey === plugin.plugin_key"
                  title="立即运行一次该独立定时插件"
                  @click="handleRunScheduledPlugin(plugin)"
                >
                  <Zap class="mr-1 h-3 w-3" />
                  {{ runningPluginKey === plugin.plugin_key ? '运行中' : '立即运行' }}
                </Button>
                <Button
                  v-if="canWritePlugin && plugin.source_type === 'custom_py'"
                  variant="ghost"
                  size="sm"
                  class="h-7 px-2 text-xs"
                  :disabled="testingPluginKey === plugin.plugin_key"
                  title="安全试运行测试（代码检查 + 初始化）"
                  @click="handleTestCustomPlugin(plugin)"
                >
                  <Play class="mr-1 h-3 w-3" />
                  {{ testingPluginKey === plugin.plugin_key ? '测试中' : '试运行' }}
                </Button>
                <Button
                  v-if="plugin.source_type === 'custom_py'"
                  variant="ghost"
                  size="sm"
                  class="h-7 px-2 text-xs"
                  title="查看最近 20 条运行日志与熔断状态"
                  @click="openPluginLogs(plugin)"
                >
                  <FileText class="mr-1 h-3 w-3" />
                  日志
                </Button>
                <Button
                  v-if="canWritePlugin && plugin.source_type === 'custom_py'"
                  variant="ghost"
                  size="sm"
                  class="h-7 px-2 text-xs text-red-500 hover:text-red-600"
                  :disabled="deleteMutation.isPending.value"
                  title="删除自定义插件"
                  @click="handleDeleteCustom(plugin)"
                >
                  <Trash2 class="h-3.5 w-3.5" />
                </Button>
                <Button
                  v-if="canWritePlugin"
                  variant="ghost"
                  size="sm"
                  class="h-7 text-xs px-2"
                  @click="openConfig(plugin)"
                >
                  <Settings2 class="mr-1 h-3.5 w-3.5" />
                  配置
                </Button>
                <Button
                  v-if="canWritePlugin"
                  variant="outline"
                  size="sm"
                  class="h-7 text-xs"
                  @click="handleToggle(plugin)"
                >
                  {{ plugin.enabled ? '禁用' : '启用' }}
                </Button>
              </div>
            </div>
            <p v-if="plugin.last_error" class="mt-2 text-xs text-red-500 truncate" :title="plugin.last_error">
              {{ plugin.last_error }}
            </p>
          </CardContent>
        </Card>
      </div>
      </template>
    </div>

    <!-- Config Modal (unified with ManualOrganize glass modal) -->
    <BaseModal
      :open="Boolean(sheetOpen)"
      hide-header
      width="max-w-xl"
      z-class="z-[85]"
      @close="closeSheet"
    >
            <!-- Header -->
            <div class="flex items-center justify-between gap-3 border-b border-[hsl(var(--border)/0.45)] px-5 py-4">
              <h3 class="text-[15px] font-semibold tracking-tight text-[hsl(var(--foreground))] sm:text-base">
                配置 · {{ (currentPlugin as any)?.name || currentPlugin?.plugin_key }}
              </h3>
              <button
                type="button"
                aria-label="关闭"
                class="shrink-0 rounded-full border border-[hsl(var(--border)/0.45)] bg-[hsl(var(--background)/0.45)] p-1.5 text-[hsl(var(--muted-foreground))] backdrop-blur-md transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] active:scale-95 cursor-pointer"
                @click="closeSheet"
              >
                <X class="h-4 w-4" />
              </button>
            </div>

            <!-- Body -->
            <div class="flex-1 space-y-5 overflow-y-auto overscroll-contain p-5">
              <!-- Control section -->
              <div class="rounded-lg border border-[hsl(var(--border))] p-4 space-y-3">
                <div class="text-sm font-medium text-[hsl(var(--foreground))]">运行控制</div>
                <div class="flex items-center justify-between">
                  <span class="text-sm text-[hsl(var(--muted-foreground))]">启用插件</span>
                  <button
                    class="relative h-5 w-9 rounded-full transition-colors"
                    :class="configState.enabled ? 'bg-[hsl(var(--primary))]' : 'bg-[hsl(var(--muted))]'"
                    @click="configState.enabled = !configState.enabled"
                  >
                    <span
                      class="absolute top-0.5 h-4 w-4 rounded-full bg-white transition-transform"
                      :class="configState.enabled ? 'left-[18px]' : 'left-0.5'"
                    />
                  </button>
                </div>
                <div class="flex items-center justify-between">
                  <span class="text-sm text-[hsl(var(--muted-foreground))]">优先级</span>
                  <Input v-model="configState.priority" type="number" class="h-8 w-24 text-sm" />
                </div>
              </div>

              <!-- Config fields section -->
              <div class="rounded-lg border border-[hsl(var(--border))] p-4 space-y-3">
                <div class="text-sm font-medium text-[hsl(var(--foreground))]">全局配置</div>
                <template v-if="useStructuredForm">
                  <div v-for="field in configFields" :key="field.key" class="space-y-1">
                    <label class="text-xs font-medium text-[hsl(var(--foreground))]">
                      {{ field.label || field.key }}
                    </label>
                    <!-- Switch -->
                    <div v-if="field.input_type === 'switch'" class="flex items-center">
                      <button
                        class="relative h-5 w-9 rounded-full transition-colors"
                        :class="configState.configData[field.key] ? 'bg-[hsl(var(--primary))]' : 'bg-[hsl(var(--muted))]'"
                        @click="configState.configData[field.key] = !configState.configData[field.key]"
                      >
                        <span
                          class="absolute top-0.5 h-4 w-4 rounded-full bg-white transition-transform"
                          :class="configState.configData[field.key] ? 'left-[18px]' : 'left-0.5'"
                        />
                      </button>
                    </div>
                    <!-- Number -->
                    <Input
                      v-else-if="field.input_type === 'number'"
                      v-model="configState.configData[field.key]"
                      type="number"
                      :placeholder="field.placeholder || ''"
                      class="h-8 text-sm"
                    />
                    <!-- Textarea -->
                    <textarea
                      v-else-if="field.input_type === 'textarea'"
                      v-model="configState.configData[field.key]"
                      :placeholder="field.placeholder || ''"
                      rows="3"
                      class="w-full rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-3 py-2 text-sm text-[hsl(var(--foreground))] placeholder:text-[hsl(var(--muted-foreground))] focus:outline-none focus:ring-1 focus:ring-[hsl(var(--ring))]"
                    />
                    <!-- Password -->
                    <Input
                      v-else-if="field.input_type === 'password'"
                      v-model="configState.configData[field.key]"
                      type="password"
                      :placeholder="field.placeholder || ''"
                      class="h-8 text-sm"
                    />
                    <!-- Text (default) -->
                    <Input
                      v-else
                      v-model="configState.configData[field.key]"
                      :placeholder="field.placeholder || ''"
                      class="h-8 text-sm"
                    />
                    <p v-if="field.description" class="text-[11px] text-[hsl(var(--muted-foreground))]">
                      {{ field.description }}
                    </p>
                  </div>
                </template>
                <template v-else>
                  <textarea
                    v-model="configState.configText"
                    rows="10"
                    class="w-full rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-3 py-2 text-sm font-mono text-[hsl(var(--foreground))] placeholder:text-[hsl(var(--muted-foreground))] focus:outline-none focus:ring-1 focus:ring-[hsl(var(--ring))]"
                    placeholder="{}"
                  />
                </template>
              </div>

              <!-- Task config fields info -->
              <div v-if="taskConfigFields.length" class="rounded-lg border border-[hsl(var(--border))] p-4 space-y-3">
                <div class="text-sm font-medium text-[hsl(var(--foreground))]">任务配置说明</div>
                <div v-for="field in taskConfigFields" :key="field.key" class="space-y-0.5">
                  <div class="text-xs font-medium text-[hsl(var(--foreground))]">{{ field.label || field.key }}</div>
                  <div class="text-[11px] text-[hsl(var(--muted-foreground))]">{{ field.description || '未提供说明' }}</div>
                </div>
              </div>
            </div>

            <!-- Footer -->
            <div class="border-t border-[hsl(var(--border))] px-5 py-3 flex justify-end gap-2">
              <Button variant="outline" size="sm" @click="closeSheet">取消</Button>
              <Button size="sm" :disabled="saveMutation.isPending.value" @click="submitConfig">
                保存
              </Button>
            </div>
          </BaseModal>

    <!-- Custom Plugin Upload Modal -->
    <BaseModal
      :open="Boolean(uploadOpen)"
      hide-header
      width="max-w-lg"
      z-class="z-[85]"
      @close="uploadOpen = false"
    >
          <div class="flex items-center justify-between border-b border-[hsl(var(--border))] px-5 py-4">
            <div>
              <h3 class="text-base font-semibold text-[hsl(var(--foreground))]">
                上传自定义插件
              </h3>
              <p class="text-xs text-[hsl(var(--muted-foreground))]">
                支持单个 .py 文件（≤ {{ Math.round((uploadPolicy?.max_bytes || 262144) / 1024) }} KB），持久保存在 data/custom_plugins/
              </p>
            </div>
            <button class="text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]" @click="uploadOpen = false">
              <X class="h-5 w-5" />
            </button>
          </div>

          <div class="space-y-4 p-5">
            <div class="space-y-1.5">
              <label class="text-xs font-medium text-[hsl(var(--foreground))]">触发类型（用于下载模板与归档存储）</label>
              <select
                v-model="uploadKind"
                class="h-9 w-full rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs"
              >
                <option value="cas">追剧转存后置（cas）</option>
                <option value="organize">整理入库后置（organize）</option>
                <option value="schedule">独立定时任务（schedule · Cron）</option>
                <option value="sync">跨盘同步后置（sync）</option>
              </select>
            </div>
            <div class="rounded-lg border border-amber-500/30 bg-amber-500/5 p-3 text-xs space-y-1.5">
              <div class="flex items-center gap-1.5 font-medium text-amber-700 dark:text-amber-300">
                <ShieldCheck class="h-4 w-4 shrink-0" />
                已开启 5 层容器防瘫痪与防网络爆破护栏
              </div>
              <ul class="list-disc pl-5 space-y-0.5 text-[hsl(var(--muted-foreground))]">
                <li>仅超级管理员可上传，新插件<strong>默认禁用</strong>且禁止覆盖系统内置插件</li>
                <li>静态 AST 安全扫描：拦截 <code class="text-[11px]">subprocess / os.system / eval / exec / shutil.rmtree</code> 与顶层死循环</li>
                <li>超时隔离：单次钩子执行上限 <strong>{{ uploadPolicy?.timeout_sec || 30 }}s</strong>（初始化 10s），绝不拖死主进程</li>
                <li>网络防爆破：单插件频控 <strong>{{ uploadPolicy?.max_calls_per_min || 30 }} 次/分钟</strong> + 外联 URL 安全校验</li>
                <li>异常隔离与熔断：连续异常或超时 <strong>{{ uploadPolicy?.max_consecutive_errors || 5 }} 次</strong>自动熔断禁用，不影响其他插件</li>
              </ul>
            </div>

            <div class="space-y-2">
              <label class="text-xs font-medium text-[hsl(var(--foreground))]">选择插件文件（.py）</label>
              <input
                ref="fileInputRef"
                type="file"
                accept=".py,text/x-python"
                class="block w-full text-xs text-[hsl(var(--foreground))] file:mr-3 file:rounded-md file:border-0 file:bg-[hsl(var(--primary))] file:px-3 file:py-1.5 file:text-xs file:font-medium file:text-[hsl(var(--primary-foreground))] hover:file:opacity-90"
                @change="handleFileSelect"
              />
              <p v-if="uploadFile" class="text-xs text-[hsl(var(--muted-foreground))]">
                已选择：{{ uploadFile.name }}（{{ (uploadFile.size / 1024).toFixed(1) }} KB）
              </p>
            </div>

            <label class="flex items-center gap-2 text-xs text-[hsl(var(--foreground))] cursor-pointer select-none">
              <input v-model="uploadOverwrite" type="checkbox" class="rounded border-[hsl(var(--border))]" />
              覆盖已存在的同名自定义插件（升级/修改插件时勾选）
            </label>
          </div>

          <div class="flex items-center justify-between border-t border-[hsl(var(--border))] px-5 py-3">
            <Button variant="ghost" size="sm" class="text-xs" @click="handleDownloadTemplate(uploadKind)">
              <Download class="mr-1 h-3.5 w-3.5" />
              下载当前类型模板
            </Button>
            <div class="flex items-center gap-2">
              <Button variant="outline" size="sm" @click="uploadOpen = false">取消</Button>
              <Button
                size="sm"
                :disabled="!uploadFile || uploadMutation.isPending.value"
                @click="uploadMutation.mutate()"
              >
                <Upload class="mr-1 h-3.5 w-3.5" />
                {{ uploadMutation.isPending.value ? '校验上传中...' : '校验并上传' }}
              </Button>
            </div>
          </div>
        </BaseModal>

    <!-- v2.35.0: Custom Plugin Runtime Logs & Circuit Breaker Modal -->
    <BaseModal
      :open="Boolean(logsDialogOpen)"
      hide-header
      width="max-w-2xl"
      z-class="z-[85]"
      @close="logsDialogOpen = false"
    >
          <div class="flex items-center justify-between border-b border-[hsl(var(--border))] px-5 py-4">
            <div>
              <h3 class="text-base font-semibold text-[hsl(var(--foreground))]">
                插件运行日志 · {{ logsPluginKey }}
              </h3>
              <p class="text-xs text-[hsl(var(--muted-foreground))]">
                最近 20 条运行/试运行记录与实时熔断器状态
              </p>
            </div>
            <button class="text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]" @click="logsDialogOpen = false">
              <X class="h-5 w-5" />
            </button>
          </div>
          <div class="max-h-[65dvh] overflow-y-auto p-5 space-y-3 text-xs">
            <div v-if="logsData" class="flex flex-wrap items-center gap-3 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] px-3 py-2">
              <span>连续异常：<strong>{{ logsData.consecutive_errors }} / {{ logsData.max_consecutive_errors }}</strong></span>
              <span :class="logsData.circuit_open ? 'text-destructive font-semibold' : 'text-emerald-600 dark:text-emerald-400'">
                熔断状态：{{ logsData.circuit_open ? '已自动熔断（重新启用将自动复位）' : '正常' }}
              </span>
            </div>
            <div v-if="logsData?.circuit_reason" class="rounded-lg border border-destructive/30 bg-destructive/5 px-3 py-2 text-destructive">
              熔断原因：{{ logsData.circuit_reason }}
            </div>
            <div v-if="logsLoading" class="py-6 text-center text-[hsl(var(--muted-foreground))]">加载中...</div>
            <div v-else-if="!logsData?.logs?.length" class="rounded-lg border border-dashed border-[hsl(var(--border))] py-8 text-center text-[hsl(var(--muted-foreground))]">
              暂无运行或试运行记录，可先点击卡片上的「试运行」按钮测试插件加载。
            </div>
            <div v-else class="divide-y divide-[hsl(var(--border)/0.6)] rounded-lg border border-[hsl(var(--border))]">
              <div v-for="(entry, idx) in logsData.logs" :key="idx" class="px-3 py-2 space-y-0.5">
                <div class="flex items-center justify-between gap-2">
                  <div class="flex items-center gap-2">
                    <Badge :variant="entry.ok ? 'default' : 'destructive'" class="text-[10px]">
                      {{ entry.ok ? '成功' : '失败' }}
                    </Badge>
                    <span class="font-mono font-medium">{{ entry.hook }}</span>
                    <span class="text-[hsl(var(--muted-foreground))]">{{ entry.duration_ms }} ms</span>
                  </div>
                  <span class="text-[11px] text-[hsl(var(--muted-foreground))]">{{ formatTime(entry.at) }}</span>
                </div>
                <p class="text-[11px] text-[hsl(var(--foreground)/0.85)] break-all">{{ entry.message }}</p>
              </div>
            </div>
          </div>
          <div class="flex items-center justify-end gap-2 border-t border-[hsl(var(--border))] px-5 py-3">
            <Button variant="outline" size="sm" @click="logsDialogOpen = false">关闭</Button>
          </div>
        </BaseModal>
    </div>

    <!-- 官方内建扩展居中毛玻璃配置弹窗（静态完整 z-class） -->
    <BaseModal
      :open="activeBuiltinKey !== null"
      :title="activeBuiltinMeta?.title || '扩展配置'"
      :subtitle="activeBuiltinMeta?.subtitle"
      :width="activeBuiltinWidth"
      z-class="z-[85]"
      body-class="p-5"
      @close="closeBuiltinModal"
    >
      <template v-if="activeBuiltin?.badge_label" #header-extra>
        <span :class="badgeClass">{{ activeBuiltin.badge_label }}</span>
      </template>
      <Dl302EdgeGatewayPanel v-if="activeBuiltinKey === 'edge_gateway'" />
      <PtQbModalPanel v-else-if="activeBuiltinKey === 'pt_qb'" />
      <MusicStrmModalPanel
        v-else-if="activeBuiltinKey === 'music_strm'"
        :can-write="!!activeBuiltin?.can_write && activeBuiltin?.licensed !== false"
      />
      <SiteCheckinModalPanel v-else-if="activeBuiltinKey === 'site_checkin'" />
      <LibraryHealthSection v-else-if="activeBuiltinKey === 'library_health'" />
      <div v-else-if="activeBuiltinKey === 'openlist_drive'" class="space-y-4 text-xs leading-relaxed">
        <div class="rounded-xl border border-amber-500/35 bg-amber-500/10 p-3.5 text-amber-800 dark:text-amber-200">
          <h4 class="mb-1 font-semibold">海外与边缘网盘挂载</h4>
          开启扩展后，在「网盘账号 → 添加账号」中新增 <b>OpenList 边缘网盘</b>，选择具体的影视子目录，不能选择根目录。支持 302 直连与代理播放，系统会自动阻止循环挂载。
        </div>
        <ul class="list-disc space-y-1.5 pl-4 text-[hsl(var(--muted-foreground))]">
          <li>仅用于聚合挂载 PikPak / OneDrive / Google Drive / SMB 等长尾存储；原生 10 盘（115/夸克/123 等）请优先使用原生驱动。</li>
          <li>与原生 10 盘扫描缓存 100% 物理隔离，且自动洗版严禁对无回收站的边缘挂载执行物理强删。</li>
          <li>强烈建议在 OpenList 为影视目录创建独立只读子账号，切勿填入最高管理员账密。</li>
        </ul>
        <div class="flex justify-end gap-2 pt-2">
          <Button variant="outline" size="sm" @click="closeBuiltinModal">关闭</Button>
          <Button
            size="sm"
            @click="() => { closeBuiltinModal(); void router.push('/drives') }"
          >
            前往网盘账号管理
          </Button>
        </div>
        <div class="border-t border-[hsl(var(--border)/0.7)] pt-4">
          <OpenListSection mode="pro_fallback" />
        </div>
      </div>
    </BaseModal>
  </div>
</template>

<style scoped>
.config-sheet-enter-active,
.config-sheet-leave-active {
  transition: opacity 0.2s ease;
}
.config-sheet-enter-active > div:last-child,
.config-sheet-leave-active > div:last-child {
  transition: transform 0.2s ease;
}
.config-sheet-enter-from,
.config-sheet-leave-to {
  opacity: 0;
}
.config-sheet-enter-from > div:last-child,
.config-sheet-leave-to > div:last-child {
  transform: translateX(100%);
}
</style>
