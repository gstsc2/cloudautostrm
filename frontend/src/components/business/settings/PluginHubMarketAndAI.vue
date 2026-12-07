<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Badge } from '@/components/ui/badge'
import { Card, CardHeader, CardTitle, CardDescription, CardContent } from '@/components/ui/card'
import {
  CheckCircle2, Clock, Download, Globe, HardDrive, Loader2, Plus, RefreshCw,
  ShieldAlert, ShieldCheck, Sparkles, Store, Trash2, X,
} from 'lucide-vue-next'
import {
  fetchPluginMarketCatalog,
  fetchPluginMarketSources,
  generatePluginWithAI,
  installPluginFromHub,
  previewPluginMarketItem,
  savePluginMarketSources,
  type PluginAIGenerateResult,
  type PluginMarketCatalogResult,
  type PluginMarketItem,
  type PluginMarketPreviewResult,
  type PluginMarketSource,
} from '@/api/extensions'
import { useToast } from '@/composables/useToast'
import { PLUGIN_WRITE } from '@/constants/permissions'
import { useAuthStore } from '@/stores/auth'
import { PLUGIN_CATEGORIES, type PluginTriggerType } from '@/types/extensions'

const props = defineProps<{
  kind: 'all' | PluginTriggerType
  showMarket: boolean
  aiModalOpen: boolean
  sourcesModalOpen: boolean
}>()

const emit = defineEmits<{
  'update:aiModalOpen': [val: boolean]
  'update:sourcesModalOpen': [val: boolean]
  installed: []
}>()

const { toast } = useToast()
const auth = useAuthStore()
const canWritePlugin = computed(() => auth.permissions.includes(PLUGIN_WRITE))

const MARKET_TRIGGER_LABELS: Record<PluginTriggerType, { label: string; cls: string }> = {
  cas: { label: '追剧转存', cls: 'bg-sky-500/12 text-sky-700 dark:text-sky-300' },
  sync: { label: '跨盘同步', cls: 'bg-indigo-500/12 text-indigo-700 dark:text-indigo-300' },
  organize: { label: '整理入库', cls: 'bg-emerald-500/12 text-emerald-700 dark:text-emerald-300' },
  schedule: { label: '独立定时', cls: 'bg-amber-500/15 text-amber-700 dark:text-amber-300' },
}

// ===== 市场清单 =====
const catalogLoading = ref(false)
const catalog = ref<PluginMarketCatalogResult | null>(null)
const marketSearch = ref('')
const marketCategory = ref<string>('全部')

const marketCategoryCounts = computed<Record<string, number>>(() => {
  const list = catalog.value?.items || []
  const counts: Record<string, number> = { 全部: list.length }
  for (const c of PLUGIN_CATEGORIES) counts[c] = 0
  for (const it of list) {
    const cat = it.category || '联动与工具'
    counts[cat] = (counts[cat] || 0) + 1
  }
  return counts
})

async function loadCatalog() {
  catalogLoading.value = true
  try {
    catalog.value = await fetchPluginMarketCatalog(props.kind)
  } catch (e: any) {
    toast.error(e?.message || '拉取扩展市场清单失败')
  } finally {
    catalogLoading.value = false
  }
}

watch(
  () => [props.showMarket, props.kind] as const,
  ([show]) => {
    if (show) loadCatalog()
  },
  { immediate: true },
)

function filteredItems(): PluginMarketItem[] {
  let list = catalog.value?.items || []
  if (marketCategory.value !== '全部') {
    list = list.filter((it) => (it.category || '联动与工具') === marketCategory.value)
  }
  const kw = marketSearch.value.trim().toLowerCase()
  if (!kw) return list
  return list.filter((it) =>
    `${it.name} ${it.plugin_key} ${it.description} ${it.category} ${it.kind} ${(it.tags || []).join(' ')}`
      .toLowerCase()
      .includes(kw),
  )
}

// ===== 安装前 AST 权限预览确认弹窗 =====
const previewOpen = ref(false)
const previewLoading = ref(false)
const previewItem = ref<PluginMarketItem | null>(null)
const previewResult = ref<PluginMarketPreviewResult | null>(null)
const installing = ref(false)

async function openInstallPreview(item: PluginMarketItem) {
  previewItem.value = item
  previewResult.value = null
  previewOpen.value = true
  previewLoading.value = true
  try {
    previewResult.value = await previewPluginMarketItem({
      kind: item.kind,
      recipe_id: item.has_inline_code ? item.id : undefined,
      source_url: item.has_inline_code ? undefined : item.source_url,
      filename: item.filename,
    })
  } catch (e: any) {
    toast.error(e?.message || '拉取插件源码进行 AST 审计失败')
    previewOpen.value = false
  } finally {
    previewLoading.value = false
  }
}

async function confirmMarketInstall() {
  if (!previewItem.value || !previewResult.value) return
  installing.value = true
  try {
    const res = await installPluginFromHub({
      kind: previewItem.value.kind,
      filename: previewResult.value.filename,
      code: previewResult.value.code,
      overwrite: true,
    })
    toast.success(`插件 ${res.plugin_key} 已安全安装（默认禁用）`, {
      description: '请切回「已安装」填写配置参数并确认后手动启用。',
    })
    previewOpen.value = false
    emit('installed')
    await loadCatalog()
  } catch (e: any) {
    toast.error(e?.message || '插件安装失败')
  } finally {
    installing.value = false
  }
}

// ===== GitHub 插件源管理弹窗 =====
const sourcesLoading = ref(false)
const sourcesSaving = ref(false)
const sourcesList = ref<PluginMarketSource[]>([])

watch(
  () => props.sourcesModalOpen,
  async (open) => {
    if (!open) return
    sourcesLoading.value = true
    try {
      sourcesList.value = await fetchPluginMarketSources()
    } catch {
      sourcesList.value = []
    } finally {
      sourcesLoading.value = false
    }
  },
)

function addEmptySource() {
  sourcesList.value.push({
    id: `src_${Date.now()}`,
    name: '',
    repo_url: '',
    manifest_url: '',
    proxy_prefix: '',
    enabled: true,
  })
}

function removeSource(idx: number) {
  sourcesList.value.splice(idx, 1)
}

async function handleSaveSources() {
  sourcesSaving.value = true
  try {
    sourcesList.value = await savePluginMarketSources(sourcesList.value)
    toast.success('已保存 GitHub 插件市场源')
    emit('update:sourcesModalOpen', false)
    if (props.showMarket) await loadCatalog()
  } catch (e: any) {
    toast.error(e?.message || '保存插件源失败')
  } finally {
    sourcesSaving.value = false
  }
}

// ===== AI 一句话生成插件弹窗 =====
const aiKind = ref<'auto' | PluginTriggerType>('auto')
const aiPrompt = ref('')
const aiPluginKey = ref('')
const aiGenerating = ref(false)
const aiResult = ref<PluginAIGenerateResult | null>(null)
const aiEditableCode = ref('')
const aiInstalling = ref(false)

const AI_PROMPT_EXAMPLES = [
  '每天早上 8:30 定时向指定站点接口发送 POST 签到请求（携带 Cookie），并把签到结果推送到 Webhook',
  '当监控或手动整理入库完成后，把作品名、季集与路径推送到 Home Assistant Webhook 触发客厅音箱播报',
  '当追剧转存完成后，向企业微信/钉钉或 Discord 机器人发送包含剧名和保存路径的通知',
  '跨盘同步任务完成后，调用 n8n Webhook 并携带 Bearer Token 与任务名称',
]

watch(
  () => props.aiModalOpen,
  (open) => {
    if (open) {
      aiKind.value = props.kind === 'all' ? 'auto' : props.kind
    }
  },
)

async function handleAIGenerate() {
  if (aiPrompt.value.trim().length < 4) {
    toast.error('请用一句话描述插件需要完成的动作')
    return
  }
  aiGenerating.value = true
  aiResult.value = null
  try {
    const res = await generatePluginWithAI({
      kind: aiKind.value,
      prompt: aiPrompt.value.trim(),
      plugin_key: aiPluginKey.value.trim() || undefined,
    })
    aiResult.value = res
    aiEditableCode.value = res.code
    if (res.ok) {
      toast.success(res.repaired ? 'AI 已自动修复并通过安全检查与试运行验证' : '生成完成，已通过安全检查与试运行验证')
    } else {
      toast.info('代码已生成但未完全通过校验，可查看下方原因或手动微调')
    }
  } catch (e: any) {
    toast.error(e?.message || 'AI 生成插件失败')
  } finally {
    aiGenerating.value = false
  }
}

async function handleInstallAICode() {
  if (!aiResult.value || !aiEditableCode.value.trim()) return
  aiInstalling.value = true
  try {
    const res = await installPluginFromHub({
      kind: aiResult.value.kind,
      filename: aiResult.value.filename,
      code: aiEditableCode.value,
      overwrite: true,
    })
    toast.success(`AI 插件 ${res.plugin_key} 已安装（默认禁用）`, {
      description: '已通过静态代码安全检查与加载测试，请配置参数后手动启用。',
    })
    emit('update:aiModalOpen', false)
    emit('installed')
  } catch (e: any) {
    toast.error(e?.message || '安装 AI 插件失败')
  } finally {
    aiInstalling.value = false
  }
}
</script>

<template>
  <!-- 扩展市场主体视图 -->
  <div v-if="showMarket" class="space-y-4">
    <div class="space-y-2 rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3.5 shadow-sm">
      <p class="text-xs text-[hsl(var(--muted-foreground))]">
        从内置官方清单或自定义 GitHub 仓库浏览并一键安装扩展插件；安装前系统会自动执行 AST 安全静态审计，拦截危险导入与主进程越权调用。
      </p>
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex flex-1 items-center gap-2 min-w-[220px]">
          <Store class="h-4 w-4 text-[hsl(var(--primary))] shrink-0" />
          <Input
            v-model="marketSearch"
            placeholder="搜索市场插件名称、分类、触发时机或标签..."
            class="h-8 max-w-sm text-xs"
          />
        </div>
        <div class="flex items-center gap-2">
          <Button variant="outline" size="sm" @click="emit('update:sourcesModalOpen', true)">
            <Globe class="mr-1 h-3.5 w-3.5" />
            GitHub 插件源（{{ catalog?.sources_count ?? 0 }}）
          </Button>
          <Button variant="outline" size="sm" :disabled="catalogLoading" @click="loadCatalog">
            <RefreshCw class="mr-1 h-3.5 w-3.5" :class="{ 'animate-spin': catalogLoading }" />
            刷新清单
          </Button>
        </div>
      </div>
      <!-- 6 大业务场景分类胶囊筛选 -->
      <div class="flex flex-wrap items-center gap-1.5 pt-1">
        <button
          v-for="cat in (['全部', ...PLUGIN_CATEGORIES] as const)"
          :key="cat"
          type="button"
          class="inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 text-[11px] font-medium transition-colors cursor-pointer"
          :class="marketCategory === cat
            ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]'
            : 'border-[hsl(var(--border))] bg-[hsl(var(--background))] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
          @click="marketCategory = cat"
        >
          <span>{{ cat }}</span>
          <span class="opacity-75">{{ marketCategoryCounts[cat] ?? 0 }}</span>
        </button>
      </div>
    </div>

    <div
      v-if="catalog?.source_errors?.length"
      class="rounded-xl border border-amber-500/30 bg-amber-500/10 px-3.5 py-2 text-xs text-amber-700 dark:text-amber-300"
    >
      部分自定义 GitHub 源拉取失败：
      <span v-for="err in catalog.source_errors" :key="err.source" class="mr-3">
        {{ err.source }}（{{ err.error }}）
      </span>
    </div>

    <div v-if="catalogLoading" class="flex items-center justify-center py-12 text-sm text-[hsl(var(--muted-foreground))]">
      <Loader2 class="mr-2 h-4 w-4 animate-spin" />
      正在加载扩展市场清单...
    </div>

    <div v-else-if="filteredItems().length === 0" class="rounded-2xl border border-dashed border-[hsl(var(--border))] py-12 text-center text-sm text-[hsl(var(--muted-foreground))]">
      暂无匹配的扩展插件，可点击右上角「GitHub 插件源」添加社区仓库，或使用「AI 一句话生成插件」。
    </div>

    <div v-else class="grid gap-4 sm:grid-cols-2">
      <Card
        v-for="item in filteredItems()"
        :key="item.id"
        class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] shadow-sm transition hover:border-[hsl(var(--primary)/0.45)]"
      >
        <CardHeader class="pb-2">
          <div class="flex items-start justify-between gap-2">
            <div class="min-w-0">
              <div class="flex items-center gap-1.5 flex-wrap">
                <CardTitle class="text-sm font-semibold">{{ item.name }}</CardTitle>
                <Badge variant="outline" class="text-[10px]">v{{ item.version }}</Badge>
                <Badge variant="secondary" class="text-[10px]">{{ item.category }}</Badge>
                <span
                  class="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[10px] font-medium"
                  :class="MARKET_TRIGGER_LABELS[item.kind]?.cls || 'bg-[hsl(var(--muted))]'"
                >
                  <Clock v-if="item.kind === 'schedule'" class="h-2.5 w-2.5" />
                  {{ MARKET_TRIGGER_LABELS[item.kind]?.label || item.kind }}
                </span>
              </div>
              <CardDescription class="mt-0.5 text-xs">
                {{ item.plugin_key }} · {{ item.source_name }} · 作者 {{ item.author }}
              </CardDescription>
            </div>
            <Badge v-if="item.has_update" class="shrink-0 bg-amber-500 text-white text-[10px]">可更新</Badge>
            <Badge v-else-if="item.installed" variant="secondary" class="shrink-0 text-[10px]">已安装</Badge>
          </div>
        </CardHeader>
        <CardContent class="space-y-3">
          <p class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
            {{ item.description || '无描述信息' }}
          </p>
          <div class="flex flex-wrap items-center gap-1.5 text-[10.5px]">
            <span
              v-if="item.permissions.network_access"
              class="inline-flex items-center gap-1 rounded-full bg-sky-500/12 px-2 py-0.5 text-sky-700 dark:text-sky-300"
            >
              <Globe class="h-3 w-3" /> 外网请求
            </span>
            <span
              v-if="item.permissions.file_access"
              class="inline-flex items-center gap-1 rounded-full bg-amber-500/12 px-2 py-0.5 text-amber-700 dark:text-amber-300"
            >
              <HardDrive class="h-3 w-3" /> 文件读写
            </span>
            <span
              v-for="hk in item.permissions.hooks"
              :key="hk"
              class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 font-mono text-[hsl(var(--muted-foreground))]"
            >
              {{ hk }}
            </span>
          </div>
          <div class="flex items-center justify-between pt-1">
            <div class="flex flex-wrap gap-1">
              <span v-for="t in item.tags" :key="t" class="text-[10px] text-[hsl(var(--muted-foreground))]">#{{ t }}</span>
            </div>
            <Button v-if="canWritePlugin" size="sm" class="h-7 text-xs" @click="openInstallPreview(item)">
              <Download class="mr-1 h-3.5 w-3.5" />
              {{ item.has_update ? '审计并更新' : item.installed ? '重装/查看' : '审计并安装' }}
            </Button>
          </div>
        </CardContent>
      </Card>
    </div>
  </div>

  <!-- 安装前 AST 权限审计弹窗 -->
  <Teleport to="body">
    <div v-if="previewOpen" class="fixed inset-0 z-[85] flex items-end justify-center p-2 sm:items-center sm:p-5">
      <div class="absolute inset-0 modal-backdrop" @click="previewOpen = false" />
      <div class="modal-surface relative z-10 flex max-h-[88dvh] w-full max-w-2xl flex-col overflow-hidden rounded-[24px] sm:rounded-[28px]">
        <div class="flex items-center justify-between border-b border-[hsl(var(--border))] px-5 py-3.5">
          <div class="flex items-center gap-2">
            <ShieldCheck class="h-4 w-4 text-emerald-500" />
            <h3 class="text-sm font-semibold">安装前 AST 安全与权限审计 · {{ previewItem?.name }}</h3>
          </div>
          <button class="text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]" @click="previewOpen = false">
            <X class="h-4 w-4" />
          </button>
        </div>
        <div class="flex-1 space-y-3 overflow-y-auto p-5 text-xs">
          <div v-if="previewLoading" class="flex items-center justify-center py-10 text-[hsl(var(--muted-foreground))]">
            <Loader2 class="mr-2 h-4 w-4 animate-spin" />
            正在拉取源码并执行静态代码安全检查...
          </div>
          <template v-else-if="previewResult">
            <div
              class="rounded-xl border p-3 space-y-1.5"
              :class="previewResult.inspect.ok ? 'border-emerald-500/30 bg-emerald-500/10' : 'border-red-500/35 bg-red-500/10'"
            >
              <div class="flex items-center gap-1.5 font-semibold">
                <CheckCircle2 v-if="previewResult.inspect.ok" class="h-4 w-4 text-emerald-600" />
                <ShieldAlert v-else class="h-4 w-4 text-red-500" />
                <span>{{ previewResult.inspect.ok ? '静态安全检查通过（无高危系统调用）' : '静态安全检查未通过' }}</span>
              </div>
              <div class="flex flex-wrap gap-2 text-[11px] text-[hsl(var(--muted-foreground))]">
                <span>类名：<code>{{ previewResult.inspect.class_name || '-' }}</code></span>
                <span>钩子：<code>{{ previewResult.inspect.hooks.join(', ') || '-' }}</code></span>
                <span>导入模块：<code>{{ previewResult.inspect.imports.join(', ') || '-' }}</code></span>
                <span>配置项：{{ previewResult.inspect.config_fields_count }} 项</span>
              </div>
              <p v-if="previewResult.inspect.error" class="text-red-600 dark:text-red-400">
                {{ previewResult.inspect.error }}
              </p>
            </div>
            <div>
              <div class="mb-1 text-[11px] font-medium text-[hsl(var(--muted-foreground))]">
                源码只读预览（{{ previewResult.filename }}）
              </div>
              <pre class="max-h-72 overflow-auto rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] p-3 font-mono text-[11px] leading-relaxed">{{ previewResult.code }}</pre>
            </div>
          </template>
        </div>
        <div class="flex items-center justify-end gap-2 border-t border-[hsl(var(--border))] px-5 py-3">
          <Button variant="outline" size="sm" @click="previewOpen = false">取消</Button>
          <Button
            size="sm"
            :disabled="installing || previewLoading || !previewResult?.inspect.ok"
            @click="confirmMarketInstall"
          >
            <Loader2 v-if="installing" class="mr-1 h-3.5 w-3.5 animate-spin" />
            确认安全安装（默认禁用）
          </Button>
        </div>
      </div>
    </div>
  </Teleport>

  <!-- GitHub 插件源管理弹窗 -->
  <Teleport to="body">
    <div v-if="sourcesModalOpen" class="fixed inset-0 z-[85] flex items-end justify-center p-2 sm:items-center sm:p-5">
      <div class="absolute inset-0 modal-backdrop" @click="emit('update:sourcesModalOpen', false)" />
      <div class="modal-surface relative z-10 flex max-h-[88dvh] w-full max-w-2xl flex-col overflow-hidden rounded-[24px] sm:rounded-[28px]">
        <div class="flex items-center justify-between border-b border-[hsl(var(--border))] px-5 py-3.5">
          <div>
            <h3 class="text-sm font-semibold">自定义 GitHub 插件市场源</h3>
            <p class="text-[11px] text-[hsl(var(--muted-foreground))]">支持填写 GitHub 仓库地址或 plugins.json 清单直链，可选配置国内加速代理前缀</p>
          </div>
          <button class="text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]" @click="emit('update:sourcesModalOpen', false)">
            <X class="h-4 w-4" />
          </button>
        </div>
        <div class="flex-1 space-y-3 overflow-y-auto p-5">
          <div v-if="sourcesLoading" class="py-8 text-center text-xs text-[hsl(var(--muted-foreground))]">加载中...</div>
          <div v-else-if="sourcesList.length === 0" class="rounded-xl border border-dashed border-[hsl(var(--border))] py-8 text-center text-xs text-[hsl(var(--muted-foreground))]">
            尚未添加自定义 GitHub 插件源，点击下方按钮添加。
          </div>
          <div
            v-for="(src, idx) in sourcesList"
            :key="src.id || idx"
            class="space-y-2 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.2)] p-3"
          >
            <div class="flex items-center justify-between gap-2">
              <Input v-model="src.name" placeholder="插件源名称，如 社区插件库" class="h-8 text-xs flex-1" />
              <label class="flex items-center gap-1.5 text-xs shrink-0 cursor-pointer">
                <input v-model="src.enabled" type="checkbox" class="rounded" /> 启用
              </label>
              <Button variant="ghost" size="sm" class="h-7 px-2 text-red-500" @click="removeSource(idx)">
                <Trash2 class="h-3.5 w-3.5" />
              </Button>
            </div>
            <Input v-model="src.repo_url" placeholder="GitHub 仓库（如 https://github.com/owner/repo）或留空直接填下方清单 URL" class="h-8 text-xs" />
            <div class="grid gap-2 sm:grid-cols-2">
              <Input v-model="src.manifest_url" placeholder="plugins.json 清单 URL（填仓库时可留空自动推导）" class="h-8 text-xs" />
              <Input v-model="src.proxy_prefix" placeholder="国内加速代理前缀（可选，如 https://gh-proxy.com）" class="h-8 text-xs" />
            </div>
          </div>
          <Button v-if="canWritePlugin" variant="outline" size="sm" @click="addEmptySource">
            <Plus class="mr-1 h-3.5 w-3.5" /> 添加 GitHub 插件源
          </Button>
        </div>
        <div class="flex items-center justify-end gap-2 border-t border-[hsl(var(--border))] px-5 py-3">
          <Button variant="outline" size="sm" @click="emit('update:sourcesModalOpen', false)">取消</Button>
          <Button size="sm" :disabled="!canWritePlugin || sourcesSaving" @click="handleSaveSources">
            <Loader2 v-if="sourcesSaving" class="mr-1 h-3.5 w-3.5 animate-spin" />
            保存插件源
          </Button>
        </div>
      </div>
    </div>
  </Teleport>

  <!-- AI 一句话生成插件弹窗 -->
  <Teleport to="body">
    <div v-if="aiModalOpen" class="fixed inset-0 z-[85] flex items-end justify-center p-2 sm:items-center sm:p-5">
      <div class="absolute inset-0 modal-backdrop" @click="emit('update:aiModalOpen', false)" />
      <div class="modal-surface relative z-10 flex max-h-[88dvh] w-full max-w-3xl flex-col overflow-hidden rounded-[24px] sm:rounded-[28px]">
        <div class="flex items-center justify-between border-b border-[hsl(var(--border))] px-5 py-3.5">
          <div class="flex items-center gap-2">
            <Sparkles class="h-4 w-4 text-amber-500" />
            <h3 class="text-sm font-semibold">AI 一句话生成自定义插件</h3>
          </div>
          <button class="text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]" @click="emit('update:aiModalOpen', false)">
            <X class="h-4 w-4" />
          </button>
        </div>
        <div class="flex-1 space-y-4 overflow-y-auto p-5 text-xs">
          <div class="grid gap-3 sm:grid-cols-2">
            <div>
              <label class="mb-1 block font-medium">触发时机</label>
              <select
                v-model="aiKind"
                class="h-9 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs"
              >
                <option value="auto">✨ 智能识别触发时机（推荐）</option>
                <option value="cas">追剧转存后置（cas）</option>
                <option value="organize">整理入库后置（organize）</option>
                <option value="schedule">独立定时任务（schedule · Cron）</option>
                <option value="sync">跨盘同步后置（sync）</option>
              </select>
            </div>
            <div>
              <label class="mb-1 block font-medium">插件英文标识（可选）</label>
              <Input v-model="aiPluginKey" placeholder="留空自动生成，如 wecom_markdown_push" class="h-9 text-xs" />
            </div>
          </div>
          <div>
            <label class="mb-1 block font-medium">用一句话描述插件功能</label>
            <textarea
              v-model="aiPrompt"
              rows="3"
              placeholder="例如：当追剧转存完成后，向我的 Bark 或企业微信机器人发送剧名、保存路径和当前时间..."
              class="w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] p-3 text-xs leading-relaxed focus:outline-none focus:ring-2 focus:ring-[hsl(var(--primary)/0.3)]"
            />
            <div class="mt-1.5 flex flex-wrap gap-1.5">
              <button
                v-for="ex in AI_PROMPT_EXAMPLES"
                :key="ex"
                type="button"
                class="rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] px-2.5 py-1 text-[10.5px] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                @click="aiPrompt = ex"
              >
                示例：{{ ex.slice(0, 26) }}…
              </button>
            </div>
          </div>

          <div class="flex justify-end">
            <Button size="sm" :disabled="!canWritePlugin || aiGenerating || aiPrompt.trim().length < 4" @click="handleAIGenerate">
              <Loader2 v-if="aiGenerating" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
              <Sparkles v-else class="mr-1.5 h-3.5 w-3.5" />
              {{ aiGenerating ? '正在生成并执行安全检查与试运行...' : '生成并自动安全验证' }}
            </Button>
          </div>

          <div v-if="aiResult" class="space-y-3 border-t border-[hsl(var(--border))] pt-4">
            <div
              class="rounded-xl border p-3 space-y-1"
              :class="aiResult.ok ? 'border-emerald-500/35 bg-emerald-500/10' : 'border-amber-500/35 bg-amber-500/10'"
            >
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="flex items-center gap-1.5 font-semibold">
                  <CheckCircle2 v-if="aiResult.ok" class="h-4 w-4 text-emerald-600" />
                  <ShieldAlert v-else class="h-4 w-4 text-amber-600" />
                  <span>{{ aiResult.ok ? '安全检查与沙箱试运行全部通过' : '生成完成，存在待修正告警' }}</span>
                  <Badge v-if="aiResult.repaired" variant="secondary" class="text-[10px]">已自动自修复 1 轮</Badge>
                </div>
                <span class="font-mono text-[11px] text-[hsl(var(--muted-foreground))]">{{ aiResult.filename }}</span>
              </div>
              <p class="text-[11px] text-[hsl(var(--muted-foreground))]">{{ aiResult.dry_run_message }}</p>
              <p v-if="aiResult.inspect.error" class="text-[11px] text-red-600 dark:text-red-400">{{ aiResult.inspect.error }}</p>
            </div>
            <div>
              <label class="mb-1 block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">
                生成源码（安装前可自由审阅或微调）
              </label>
              <textarea
                v-model="aiEditableCode"
                rows="12"
                class="w-full rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] p-3 font-mono text-[11px] leading-relaxed focus:outline-none"
              />
            </div>
          </div>
        </div>
        <div class="flex items-center justify-end gap-2 border-t border-[hsl(var(--border))] px-5 py-3">
          <Button variant="outline" size="sm" @click="emit('update:aiModalOpen', false)">关闭</Button>
          <Button
            v-if="aiResult"
            size="sm"
            :disabled="!canWritePlugin || aiInstalling || !aiEditableCode.trim()"
            @click="handleInstallAICode"
          >
            <Loader2 v-if="aiInstalling" class="mr-1 h-3.5 w-3.5 animate-spin" />
            一键安全安装（默认禁用）
          </Button>
        </div>
      </div>
    </div>
  </Teleport>
</template>
