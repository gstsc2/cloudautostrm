<script setup lang="ts">
import { ref, computed, reactive } from 'vue'
import { Card, CardHeader, CardTitle, CardDescription, CardContent } from '@/components/ui/card'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Skeleton } from '@/components/ui/skeleton'
import { Badge } from '@/components/ui/badge'
import { Download, FileText, Play, Puzzle, RefreshCw, Settings2, ShieldCheck, Sparkles, Store, Trash2, Upload, X } from 'lucide-vue-next'
import PluginHubMarketAndAI from '@/components/business/settings/PluginHubMarketAndAI.vue'
import { usePluginsQuery, useSyncPluginsQuery } from '@/hooks/queries/extensions'
import { useMutation, useQuery, useQueryClient } from '@tanstack/vue-query'
import {
  deleteCustomPlugin,
  downloadPluginTemplate,
  fetchCustomPluginLogs,
  fetchPluginUploadPolicy,
  refreshPlugins,
  refreshSyncPlugins,
  testCustomPlugin,
  updatePlugin,
  updateSyncPlugin,
  uploadCustomPlugin,
  type PluginRuntimeLogsResult,
} from '@/api/extensions'
import { formatTime } from '@/lib/monitorOrganize'
import { useToast } from '@/composables/useToast'
import type { PluginItem, ConfigFieldItem } from '@/types/extensions'

const viewMode = ref<'installed' | 'market'>('installed')
const activeTab = ref<'cas' | 'sync'>('cas')
const aiModalOpen = ref(false)
const sourcesModalOpen = ref(false)
const queryClient = useQueryClient()
const { toast } = useToast()

function handleHubInstalled() {
  queryClient.invalidateQueries({ queryKey: ['plugins'] })
  queryClient.invalidateQueries({ queryKey: ['sync-plugins'] })
  viewMode.value = 'installed'
}

const { data: casPlugins, isLoading: casLoading } = usePluginsQuery()
const { data: syncPlugins, isLoading: syncLoading } = useSyncPluginsQuery()
const { data: uploadPolicy } = useQuery({
  queryKey: ['plugin-upload-policy'],
  queryFn: fetchPluginUploadPolicy,
  staleTime: 60_000,
})

const plugins = computed(() => activeTab.value === 'cas' ? casPlugins.value : syncPlugins.value)
const isLoading = computed(() => activeTab.value === 'cas' ? casLoading.value : syncLoading.value)

const queryKeys = computed(() => activeTab.value === 'cas' ? ['plugins'] : ['sync-plugins'])

// --- Toggle mutation ---
const toggleMutation = useMutation({
  mutationFn: ({ key, enabled }: { key: string; enabled: boolean }) =>
    activeTab.value === 'cas'
      ? updatePlugin(key, { enabled })
      : updateSyncPlugin(key, { enabled }),
  onSuccess: () => queryClient.invalidateQueries({ queryKey: queryKeys.value }),
})

// --- Refresh mutation ---
const refreshMutation = useMutation({
  mutationFn: () => activeTab.value === 'cas' ? refreshPlugins() : refreshSyncPlugins(),
  onSuccess: () => queryClient.invalidateQueries({ queryKey: queryKeys.value }),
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
    const key = currentPlugin.value!.plugin_key
    return activeTab.value === 'cas'
      ? updatePlugin(key, payload)
      : updateSyncPlugin(key, payload)
  },
  onSuccess: () => {
    queryClient.invalidateQueries({ queryKey: queryKeys.value })
    sheetOpen.value = false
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

function handleToggle(pluginKey: string, currentEnabled: boolean) {
  toggleMutation.mutate({ key: pluginKey, enabled: !currentEnabled })
}

// --- Priority inline edit ---
const editingPriority = ref<string | null>(null)
const priorityValue = ref(0)

function startEditPriority(plugin: PluginItem) {
  editingPriority.value = plugin.plugin_key
  priorityValue.value = plugin.priority
}

const priorityMutation = useMutation({
  mutationFn: ({ key, priority }: { key: string; priority: number }) =>
    activeTab.value === 'cas'
      ? updatePlugin(key, { priority })
      : updateSyncPlugin(key, { priority }),
  onSuccess: () => {
    queryClient.invalidateQueries({ queryKey: queryKeys.value })
    editingPriority.value = null
  },
})

function savePriority(pluginKey: string) {
  priorityMutation.mutate({ key: pluginKey, priority: priorityValue.value })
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

async function handleDownloadTemplate() {
  try {
    const { blob, filename } = await downloadPluginTemplate(activeTab.value)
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
    return uploadCustomPlugin(activeTab.value, uploadFile.value, uploadOverwrite.value)
  },
  onSuccess: (item) => {
    queryClient.invalidateQueries({ queryKey: queryKeys.value })
    uploadOpen.value = false
    uploadFile.value = null
    toast.success(`自定义插件 ${item.plugin_key} 已上传（默认禁用）`, {
      description: '请点击「配置」填写参数并确认无误后再手动启用。',
    })
  },
})

const deleteMutation = useMutation({
  mutationFn: (pluginKey: string) => deleteCustomPlugin(activeTab.value, pluginKey),
  onSuccess: (res) => {
    queryClient.invalidateQueries({ queryKey: queryKeys.value })
    toast.success(`已删除自定义插件：${res.plugin_key}`)
  },
})

function handleDeleteCustom(plugin: PluginItem) {
  if (!window.confirm(`确定删除自定义插件「${plugin.plugin_key}」吗？对应的 .py 文件与配置将被永久移除。`)) {
    return
  }
  deleteMutation.mutate(plugin.plugin_key)
}

// --- v2.35.0: 自定义插件在线干跑测试 & 最近运行日志/熔断状态 ---
const testingPluginKey = ref<string | null>(null)
const logsDialogOpen = ref(false)
const logsLoading = ref(false)
const logsPluginKey = ref('')
const logsData = ref<PluginRuntimeLogsResult | null>(null)

async function handleTestCustomPlugin(plugin: PluginItem) {
  testingPluginKey.value = plugin.plugin_key
  try {
    const res = await testCustomPlugin(activeTab.value, plugin.plugin_key)
    if (res.ok) {
      toast.success(res.message)
    } else {
      toast.error(res.message || '自定义插件干跑失败')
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

async function openPluginLogs(plugin: PluginItem) {
  logsPluginKey.value = plugin.plugin_key
  logsDialogOpen.value = true
  logsLoading.value = true
  try {
    logsData.value = await fetchCustomPluginLogs(activeTab.value, plugin.plugin_key)
  } catch {
    toast.error('获取插件运行日志失败')
  } finally {
    logsLoading.value = false
  }
}
</script>

<template>
  <div>
    <div class="mb-5 flex flex-wrap items-center justify-between gap-2">
      <div>
        <h2 class="text-lg font-semibold text-[hsl(var(--foreground))]">🧩 插件管理</h2>
        <p class="mt-0.5 text-sm text-[hsl(var(--muted-foreground))]">管理内置与自定义转存/同步后置插件（自定义插件持久化于 data/custom_plugins/）</p>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <Button
          v-if="uploadPolicy?.upload_enabled !== false"
          size="sm"
          class="bg-gradient-to-r from-amber-500 to-orange-500 text-white hover:from-amber-600 hover:to-orange-600 shadow-sm"
          @click="aiModalOpen = true"
        >
          <Sparkles class="mr-1 h-4 w-4" />
          AI 生成插件
        </Button>
        <Button variant="outline" size="sm" @click="handleDownloadTemplate">
          <Download class="mr-1 h-4 w-4" />
          下载模板
        </Button>
        <Button
          v-if="uploadPolicy?.upload_enabled !== false"
          variant="outline"
          size="sm"
          @click="openUploadDialog"
        >
          <Upload class="mr-1 h-4 w-4" />
          上传插件
        </Button>
        <Button variant="outline" size="sm" :disabled="refreshMutation.isPending.value" @click="refreshMutation.mutate()">
          <RefreshCw class="mr-1 h-4 w-4" :class="{ 'animate-spin': refreshMutation.isPending.value }" />
          扫描插件
        </Button>
      </div>
    </div>

    <!-- 顶层双栏：已安装 / 扩展市场 + 子类型（转存 / 同步） -->
    <div class="mb-4 flex flex-wrap items-center justify-between gap-2">
      <div class="flex gap-1 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-1 shadow-sm">
        <button
          class="inline-flex items-center gap-1.5 rounded-lg px-3.5 py-1.5 text-sm font-medium transition-colors cursor-pointer"
          :class="viewMode === 'installed' ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))] shadow-sm' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
          @click="viewMode = 'installed'"
        >
          <Puzzle class="h-3.5 w-3.5" />
          已安装
        </button>
        <button
          class="inline-flex items-center gap-1.5 rounded-lg px-3.5 py-1.5 text-sm font-medium transition-colors cursor-pointer"
          :class="viewMode === 'market' ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))] shadow-sm' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
          @click="viewMode = 'market'"
        >
          <Store class="h-3.5 w-3.5" />
          扩展市场
        </button>
      </div>

      <div class="flex gap-1 rounded-lg bg-[hsl(var(--muted))] p-1 w-fit">
        <button
          class="rounded-md px-3 py-1.5 text-xs font-medium transition-colors cursor-pointer"
          :class="activeTab === 'cas' ? 'bg-[hsl(var(--background))] text-[hsl(var(--foreground))] shadow-sm' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
          @click="activeTab = 'cas'"
        >
          转存插件
        </button>
        <button
          class="rounded-md px-3 py-1.5 text-xs font-medium transition-colors cursor-pointer"
          :class="activeTab === 'sync' ? 'bg-[hsl(var(--background))] text-[hsl(var(--foreground))] shadow-sm' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
          @click="activeTab = 'sync'"
        >
          同步插件
        </button>
      </div>
    </div>
    <p class="-mt-2 text-xs text-[hsl(var(--muted-foreground))]">
      「转存插件」在追剧任务转存完成后触发（如自动解压、通知、刷库）；「同步插件」在跨盘/本地同步任务结束后触发，按需启用即可。
    </p>

    <!-- 扩展市场 + GitHub 插件源 + AI 一句话生成弹窗 -->
    <PluginHubMarketAndAI
      v-model:ai-modal-open="aiModalOpen"
      v-model:sources-modal-open="sourcesModalOpen"
      :kind="activeTab"
      :show-market="viewMode === 'market'"
      @installed="handleHubInstalled"
    />

    <template v-if="viewMode === 'installed'">
    <!-- Loading -->
    <div v-if="isLoading" class="grid gap-4 sm:grid-cols-2">
      <Skeleton v-for="i in 4" :key="i" class="h-32 rounded-lg" />
    </div>

    <!-- Empty -->
    <div
      v-else-if="!plugins || plugins.length === 0"
      class="flex flex-col items-center justify-center py-16"
    >
      <div class="mb-3 flex h-12 w-12 items-center justify-center rounded-full bg-[hsl(var(--muted))]">
        <Puzzle class="h-6 w-6 text-[hsl(var(--muted-foreground))]" />
      </div>
      <p class="text-sm text-[hsl(var(--muted-foreground))]">暂无可用插件，可先执行扫描</p>
    </div>

    <!-- Plugin grid -->
    <div v-else class="grid gap-4 sm:grid-cols-2">
      <Card
        v-for="plugin in plugins"
        :key="plugin.plugin_key"
        class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] shadow-sm"
      >
        <CardHeader class="pb-2">
          <div class="flex items-center justify-between gap-2">
            <div class="flex items-center gap-1.5 min-w-0">
              <CardTitle class="text-sm font-medium truncate">{{ plugin.plugin_key }}</CardTitle>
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
          <div class="flex items-center justify-between">
            <!-- Priority -->
            <div class="flex items-center gap-1.5">
              <span class="text-xs text-[hsl(var(--muted-foreground))]">优先级:</span>
              <template v-if="editingPriority === plugin.plugin_key">
                <Input
                  v-model="priorityValue"
                  type="number"
                  class="h-6 w-16 text-xs"
                  @keyup.enter="savePriority(plugin.plugin_key)"
                  @blur="savePriority(plugin.plugin_key)"
                />
              </template>
              <button
                v-else
                class="text-xs font-mono text-[hsl(var(--foreground))] hover:underline cursor-pointer"
                @click="startEditPriority(plugin)"
              >
                {{ plugin.priority }}
              </button>
            </div>
            <!-- Actions -->
            <div class="flex flex-wrap items-center gap-1">
              <Button
                v-if="plugin.source_type === 'custom_py'"
                variant="ghost"
                size="sm"
                class="h-7 px-2 text-xs"
                :disabled="testingPluginKey === plugin.plugin_key"
                title="安全干跑测试（AST 复检 + 初始化）"
                @click="handleTestCustomPlugin(plugin)"
              >
                <Play class="mr-1 h-3 w-3" />
                {{ testingPluginKey === plugin.plugin_key ? '测试中' : '干跑' }}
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
                v-if="plugin.source_type === 'custom_py'"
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
                variant="ghost"
                size="sm"
                class="h-7 text-xs px-2"
                @click="openConfig(plugin)"
              >
                <Settings2 class="mr-1 h-3.5 w-3.5" />
                配置
              </Button>
              <Button
                variant="outline"
                size="sm"
                class="h-7 text-xs"
                @click="handleToggle(plugin.plugin_key, plugin.enabled)"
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

    <!-- Config Sheet (right-side drawer) -->
    <Teleport to="body">
      <Transition name="config-sheet">
        <div v-if="sheetOpen" class="fixed inset-0 z-50 flex justify-end">
          <div class="absolute inset-0 bg-black/50" @click="closeSheet" />
          <div class="relative z-10 flex h-full w-full max-w-md flex-col bg-[hsl(var(--card))] shadow-xl overflow-y-auto">
            <!-- Header -->
            <div class="flex items-center justify-between border-b border-[hsl(var(--border))] px-5 py-4">
              <h3 class="text-base font-semibold text-[hsl(var(--foreground))]">
                配置 · {{ currentPlugin?.plugin_key }}
              </h3>
              <button class="text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]" @click="closeSheet">
                <X class="h-5 w-5" />
              </button>
            </div>

            <!-- Body -->
            <div class="flex-1 space-y-5 p-5">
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
          </div>
        </div>
      </Transition>
    </Teleport>

    <!-- Custom Plugin Upload Modal -->
    <Teleport to="body">
      <div v-if="uploadOpen" class="fixed inset-0 z-50 flex items-center justify-center p-4">
        <div class="absolute inset-0 bg-black/50" @click="uploadOpen = false" />
        <div class="relative z-10 w-full max-w-lg rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] shadow-xl">
          <div class="flex items-center justify-between border-b border-[hsl(var(--border))] px-5 py-4">
            <div>
              <h3 class="text-base font-semibold text-[hsl(var(--foreground))]">
                上传自定义{{ activeTab === 'cas' ? '转存' : '同步' }}插件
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
            <Button variant="ghost" size="sm" class="text-xs" @click="handleDownloadTemplate">
              <Download class="mr-1 h-3.5 w-3.5" />
              下载标准模板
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
        </div>
      </div>
    </Teleport>

    <!-- v2.35.0: Custom Plugin Runtime Logs & Circuit Breaker Modal -->
    <Teleport to="body">
      <div v-if="logsDialogOpen" class="fixed inset-0 z-50 flex items-center justify-center p-4">
        <div class="absolute inset-0 bg-black/50" @click="logsDialogOpen = false" />
        <div class="relative z-10 w-full max-w-2xl rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] shadow-xl overflow-hidden">
          <div class="flex items-center justify-between border-b border-[hsl(var(--border))] px-5 py-4">
            <div>
              <h3 class="text-base font-semibold text-[hsl(var(--foreground))]">
                插件运行日志 · {{ logsPluginKey }}
              </h3>
              <p class="text-xs text-[hsl(var(--muted-foreground))]">
                最近 20 条钩子/干跑执行记录与实时熔断器状态
              </p>
            </div>
            <button class="text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]" @click="logsDialogOpen = false">
              <X class="h-5 w-5" />
            </button>
          </div>
          <div class="max-h-[65vh] overflow-y-auto p-5 space-y-3 text-xs">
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
              暂无运行或干跑记录，可先点击卡片上的「干跑」按钮测试插件加载。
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
        </div>
      </div>
    </Teleport>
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
