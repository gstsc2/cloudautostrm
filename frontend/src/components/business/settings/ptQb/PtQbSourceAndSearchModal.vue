<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { AlertTriangle, CheckCircle2, Download, FlaskConical, Loader2, Search, ShieldAlert } from 'lucide-vue-next'
import BaseModal from '@/components/ui/BaseModal.vue'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import {
  extractPtQbErrorMessage,
  formatPtBytes,
  generatePtIdentifier,
  isPtQbAbortError,
  PT_MEDIA_CATEGORY_LABELS,
  PT_MISSING_PROMO_LABELS,
  PT_PROMO_BADGE_LABELS,
  PT_SOURCE_CATEGORY_HINT_LABELS,
  PT_TIER_LABELS,
  pushPtQbTorrent,
  searchPtQbTorrents,
  testPtQbSource,
  type PtMediaCategory,
  type PtMissingPromoPolicy,
  type PtPromoMode,
  type PtSearchCandidate,
  type PtSourceCategoryHint,
  type PtSourceError,
  type PtSourceItem,
  type PtSourcePreviewResult,
  type PtSourceProtocol,
} from '@/api/ptQbPlugin'
import { useToast } from '@/composables/useToast'

const props = defineProps<{
  open: boolean
  mode: 'source' | 'search'
  editingSource?: PtSourceItem | null
  sources: PtSourceItem[]
  promoMode: PtPromoMode
  missingPromoPolicy: PtMissingPromoPolicy
  canWrite: boolean
  canRun: boolean
}>()

const emit = defineEmits<{
  close: []
  'save-source': [source: PtSourceItem]
  pushed: []
}>()

const { toast } = useToast()

// --- 站点源编辑表单状态 ---
const sourceForm = reactive<PtSourceItem>({
  id: '',
  name: '',
  protocol: 'rss',
  url: '',
  rss_url: '',
  api_key: '',
  has_api_key: false,
  has_rss_url: false,
  url_masked: '',
  allow_lan: false,
  category_hint: 'auto',
  rss_auto_push: true,
  enabled: true,
})
const originalTorznabUrl = ref('')
const testingSource = ref(false)
const sourcePreview = ref<PtSourcePreviewResult | null>(null)
const sourceTestError = ref('')

// --- 手动聚合搜种状态 ---
const searchQuery = ref('')
const searchSourceId = ref('')
const acceptedOnly = ref(false)
const searching = ref(false)
const searchError = ref('')
const searchItems = ref<PtSearchCandidate[]>([])
const searchSourceErrors = ref<PtSourceError[]>([])
const lastSearchedQuery = ref('')
const pushCategories = reactive<Record<string, PtMediaCategory>>({})
const pushingGuidHash = ref<string | null>(null)

let requestSeq = 0
let abortController: AbortController | null = null

const isEditingExistingSource = computed(() => Boolean(props.editingSource?.id))
const enabledSources = computed(() => props.sources.filter((s) => s.enabled))
const modalTitle = computed(() => {
  if (props.mode === 'search') return '聚合搜种并按类型推送至 qBittorrent'
  return isEditingExistingSource.value ? '编辑 PT 站点源' : '新增 PT 站点源'
})
const modalSubtitle = computed(() => {
  if (props.mode === 'search') {
    return '复用与定时轮询一致的画质打分与保号过滤规则；推送仅传候选摘要标识，绝不裸传敏感下载链'
  }
  return '支持标准 RSS 订阅源与 Torznab 聚合检索（如 Jackett / Prowlarr），凭据与含密钥链接加密落盘'
})

const showMissingPromoBanner = computed(() => {
  return Boolean(sourcePreview.value && !sourcePreview.value.has_promo_fields && props.promoMode !== 'any')
})

const categoryHintEntries = Object.entries(PT_SOURCE_CATEGORY_HINT_LABELS) as Array<[PtSourceCategoryHint, string]>
const mediaCategoryEntries = Object.entries(PT_MEDIA_CATEGORY_LABELS) as Array<[PtMediaCategory, string]>

function abortInFlight() {
  if (abortController) {
    abortController.abort()
    abortController = null
  }
}

function resetSourceForm() {
  sourcePreview.value = null
  sourceTestError.value = ''
  if (props.editingSource) {
    sourceForm.id = props.editingSource.id
    sourceForm.name = props.editingSource.name
    sourceForm.protocol = props.editingSource.protocol
    sourceForm.url = props.editingSource.url || ''
    sourceForm.rss_url = props.editingSource.rss_url || ''
    sourceForm.api_key = props.editingSource.api_key || ''
    sourceForm.has_api_key = Boolean(props.editingSource.has_api_key)
    sourceForm.has_rss_url = Boolean(props.editingSource.has_rss_url)
    sourceForm.url_masked = props.editingSource.url_masked || ''
    sourceForm.allow_lan = Boolean(props.editingSource.allow_lan)
    sourceForm.category_hint = props.editingSource.category_hint || 'auto'
    sourceForm.rss_auto_push = Boolean(props.editingSource.rss_auto_push)
    sourceForm.enabled = Boolean(props.editingSource.enabled)
    originalTorznabUrl.value = props.editingSource.url || ''
  } else {
    sourceForm.id = generatePtIdentifier('src')
    sourceForm.name = ''
    sourceForm.protocol = 'rss'
    sourceForm.url = ''
    sourceForm.rss_url = ''
    sourceForm.api_key = ''
    sourceForm.has_api_key = false
    sourceForm.has_rss_url = false
    sourceForm.url_masked = ''
    sourceForm.allow_lan = false
    sourceForm.category_hint = 'auto'
    sourceForm.rss_auto_push = true
    sourceForm.enabled = true
    originalTorznabUrl.value = ''
  }
}

function handleProtocolChange(nextProtocol: PtSourceProtocol) {
  sourceForm.protocol = nextProtocol
  sourcePreview.value = null
  sourceTestError.value = ''
  if (nextProtocol === 'rss') {
    sourceForm.allow_lan = false
    sourceForm.url = ''
    sourceForm.api_key = ''
  } else {
    sourceForm.rss_url = ''
  }
}

function buildSourcePayload(): PtSourceItem | null {
  const name = sourceForm.name.trim()
  if (!name) {
    toast.error('请填写站点名称')
    return null
  }
  if (sourceForm.protocol === 'rss') {
    const rawRss = sourceForm.rss_url.trim()
    if (!rawRss && !sourceForm.has_rss_url) {
      toast.error('请填写标准 RSS 订阅地址')
      return null
    }
    return {
      id: sourceForm.id || generatePtIdentifier('src'),
      name,
      protocol: 'rss',
      url: '',
      rss_url: rawRss || '***',
      api_key: '',
      has_rss_url: sourceForm.has_rss_url || Boolean(rawRss),
      has_api_key: false,
      allow_lan: false,
      category_hint: sourceForm.category_hint,
      rss_auto_push: Boolean(sourceForm.rss_auto_push),
      enabled: Boolean(sourceForm.enabled),
    }
  }
  const baseUrl = sourceForm.url.trim()
  if (!baseUrl) {
    toast.error('请填写 Torznab 服务基础地址')
    return null
  }
  const apiKey = sourceForm.api_key.trim()
  return {
    id: sourceForm.id || generatePtIdentifier('src'),
    name,
    protocol: 'torznab',
    url: baseUrl,
    rss_url: '',
    api_key: apiKey || (sourceForm.has_api_key ? '***' : ''),
    has_api_key: sourceForm.has_api_key || Boolean(apiKey),
    has_rss_url: false,
    allow_lan: Boolean(sourceForm.allow_lan),
    category_hint: sourceForm.category_hint,
    rss_auto_push: Boolean(sourceForm.rss_auto_push),
    enabled: Boolean(sourceForm.enabled),
  }
}

async function handleTestSource() {
  const payload = buildSourcePayload()
  if (!payload) return
  abortInFlight()
  const seq = ++requestSeq
  const controller = new AbortController()
  abortController = controller
  testingSource.value = true
  sourceTestError.value = ''
  sourcePreview.value = null
  try {
    const res = await testPtQbSource({ source: payload }, controller.signal)
    if (seq !== requestSeq) return
    sourcePreview.value = res
    toast.success(`解析成功，已获取 ${res.items.length} 条最新预览`)
  } catch (err) {
    if (seq !== reqSeqGuard(seq) || isPtQbAbortError(err)) return
    sourceTestError.value = extractPtQbErrorMessage(err, '站点源连通性或 XML 解析失败')
  } finally {
    if (seq === requestSeq) {
      testingSource.value = false
    }
  }
}

function reqSeqGuard(seq: number): number {
  return seq === requestSeq ? seq : -1
}

function handleSaveSource() {
  if (!props.canWrite) return
  const payload = buildSourcePayload()
  if (!payload) return
  emit('save-source', payload)
}

async function handleSearch() {
  abortInFlight()
  const seq = ++requestSeq
  const controller = new AbortController()
  abortController = controller
  searching.value = true
  searchError.value = ''
  searchSourceErrors.value = []
  const q = searchQuery.value.trim()
  lastSearchedQuery.value = q
  try {
    const res = await searchPtQbTorrents(
      {
        query: q,
        source_id: searchSourceId.value || null,
        accepted_only: acceptedOnly.value,
      },
      controller.signal,
    )
    if (seq !== requestSeq) return
    searchItems.value = res.items || []
    searchSourceErrors.value = res.errors || []
    for (const item of searchItems.value) {
      const cat = item.category as PtMediaCategory
      pushCategories[item.guid_hash] = cat in PT_MEDIA_CATEGORY_LABELS ? cat : 'default'
    }
  } catch (err) {
    if (seq !== requestSeq || isPtQbAbortError(err)) return
    searchError.value = extractPtQbErrorMessage(err, '聚合搜种失败，请检查站点源与网络连接')
  } finally {
    if (seq === requestSeq) {
      searching.value = false
    }
  }
}

async function handlePushCandidate(item: PtSearchCandidate) {
  if (!props.canRun || pushingGuidHash.value) return
  pushingGuidHash.value = item.guid_hash
  try {
    const selectedCategory = pushCategories[item.guid_hash] || (item.category as PtMediaCategory) || 'default'
    await pushPtQbTorrent({
      source_id: item.source_id,
      guid_hash: item.guid_hash,
      query: lastSearchedQuery.value,
      category: selectedCategory,
    })
    toast.success(`已按「${PT_MEDIA_CATEGORY_LABELS[selectedCategory] || selectedCategory}」推送至 qBittorrent`)
    emit('pushed')
  } catch (err) {
    toast.error(extractPtQbErrorMessage(err, '推送种子失败'))
  } finally {
    pushingGuidHash.value = null
  }
}

function resolveSourceName(sourceId: string): string {
  return props.sources.find((s) => s.id === sourceId)?.name || sourceId
}

function promoBadgeClass(promo: string): string {
  if (promo === '2xfree' || promo === 'free') {
    return 'bg-emerald-500/12 text-emerald-700 dark:text-emerald-300 border-emerald-500/30'
  }
  if (promo === 'half') {
    return 'bg-amber-500/12 text-amber-700 dark:text-amber-300 border-amber-500/30'
  }
  return 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))] border-[hsl(var(--border))]'
}

function handleClose() {
  abortInFlight()
  emit('close')
}

watch(
  () => [props.open, props.mode, props.editingSource?.id] as const,
  ([isOpen, mode]) => {
    if (!isOpen) {
      abortInFlight()
      return
    }
    if (mode === 'source') {
      resetSourceForm()
    } else {
      searchError.value = ''
    }
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  abortInFlight()
})
</script>

<template>
  <BaseModal
    :open="open"
    :title="modalTitle"
    :subtitle="modalSubtitle"
    width="max-w-4xl"
    z-class="z-[90]"
    @close="handleClose"
  >
    <!-- 模式 A：站点源新增 / 编辑与连通性测试 -->
    <div v-if="mode === 'source'" class="space-y-4">
      <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <div class="space-y-1.5">
          <label class="text-xs font-medium text-[hsl(var(--foreground))]">站点名称</label>
          <Input v-model="sourceForm.name" placeholder="例如：主力综合站 / Prowlarr 剧集源" class="h-9 text-xs" />
        </div>

        <div class="space-y-1.5">
          <label class="text-xs font-medium text-[hsl(var(--foreground))]">协议类型</label>
          <select
            :value="sourceForm.protocol"
            class="h-9 w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 text-xs text-[hsl(var(--foreground))]"
            @change="handleProtocolChange(($event.target as HTMLSelectElement).value as PtSourceProtocol)"
          >
            <option value="rss">标准 RSS 订阅源（仅公网）</option>
            <option value="torznab">Torznab 聚合检索（Jackett / Prowlarr）</option>
          </select>
        </div>
      </div>

      <div v-if="sourceForm.protocol === 'rss'" class="space-y-1.5">
        <label class="text-xs font-medium text-[hsl(var(--foreground))]">
          完整 RSS 订阅地址
          <span v-if="sourceForm.has_rss_url" class="ml-1.5 font-normal text-emerald-600 dark:text-emerald-400">
            （已加密保存，留空或保持掩码即不修改）
          </span>
        </label>
        <Input
          v-model="sourceForm.rss_url"
          type="password"
          autocomplete="off"
          :placeholder="sourceForm.has_rss_url ? '已保存加密链接，重新填写将覆盖旧地址' : 'https://tracker.example.com/torrentrss.php?...'"
          class="h-9 font-mono text-xs"
        />
        <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
          为防路径型密钥泄露，完整 RSS 链接会整体加密存储；下载种子由服务端完成，绝不向前端或 qB 暴露明文订阅链接。
        </p>
      </div>

      <template v-else>
        <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div class="space-y-1.5">
            <label class="text-xs font-medium text-[hsl(var(--foreground))]">Torznab 基础地址（不含查询参数）</label>
            <Input
              v-model="sourceForm.url"
              placeholder="http://192.168.1.10:9696/1/api"
              class="h-9 font-mono text-xs"
            />
          </div>
          <div class="space-y-1.5">
            <label class="text-xs font-medium text-[hsl(var(--foreground))]">
              API 密钥
              <span v-if="sourceForm.has_api_key" class="ml-1 font-normal text-emerald-600 dark:text-emerald-400">
                （已加密保存）
              </span>
            </label>
            <Input
              v-model="sourceForm.api_key"
              type="password"
              autocomplete="off"
              :placeholder="sourceForm.has_api_key ? '留空保持原密钥；更换站点域名后须重新填写' : '输入 Jackett / Prowlarr API Key'"
              class="h-9 font-mono text-xs"
            />
          </div>
        </div>
        <p
          v-if="originalTorznabUrl && sourceForm.url.trim() && sourceForm.url.trim() !== originalTorznabUrl && sourceForm.has_api_key"
          class="rounded-lg border border-amber-500/35 bg-amber-500/10 px-3 py-2 text-[11px] text-amber-800 dark:text-amber-200"
        >
          检测到 Torznab 服务地址已变更，为防止凭据跨源泄露，更换域名或端口时请同步重新填写 API 密钥。
        </p>
      </template>

      <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <div class="space-y-1.5">
          <label class="text-xs font-medium text-[hsl(var(--foreground))]">默认分类提示</label>
          <select
            v-model="sourceForm.category_hint"
            class="h-9 w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 text-xs text-[hsl(var(--foreground))]"
          >
            <option v-for="[val, label] in categoryHintEntries" :key="val" :value="val">
              {{ label }}
            </option>
          </select>
        </div>

        <div class="flex flex-wrap items-center gap-4 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.2)] px-3.5 py-2 text-xs">
          <label class="flex items-center gap-2">
            <ToggleSwitch v-model="sourceForm.enabled" />
            <span>启用站点</span>
          </label>
          <label class="flex items-center gap-2">
            <ToggleSwitch v-model="sourceForm.rss_auto_push" />
            <span>参与定时推种</span>
          </label>
          <label v-if="sourceForm.protocol === 'torznab'" class="flex items-center gap-2">
            <ToggleSwitch v-model="sourceForm.allow_lan" />
            <span>允许局域网聚合器</span>
          </label>
        </div>
      </div>

      <div class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--card))] p-3">
        <div class="text-xs text-[hsl(var(--muted-foreground))]">
          保存前建议先执行连通测试，核对站点是否返回优惠与 H&R 字段。
        </div>
        <Button type="button" variant="outline" size="sm" :disabled="testingSource" @click="handleTestSource">
          <Loader2 v-if="testingSource" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
          <FlaskConical v-else class="mr-1.5 h-3.5 w-3.5" />
          测试连通与预览前 5 条
        </Button>
      </div>

      <div
        v-if="sourceTestError"
        class="rounded-xl border border-destructive/35 bg-destructive/10 px-3.5 py-2.5 text-xs text-destructive"
      >
        {{ sourceTestError }}
      </div>

      <div v-if="sourcePreview" class="space-y-3 rounded-xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--muted)/0.18)] p-3.5">
        <div class="flex flex-wrap items-center gap-2 text-xs">
          <span class="font-semibold text-[hsl(var(--foreground))]">解析预览（前 {{ sourcePreview.items.length }} 条）</span>
          <Badge :variant="sourcePreview.has_promo_fields ? 'default' : 'outline'" class="text-[10px]">
            {{ sourcePreview.has_promo_fields ? '含优惠字段' : '未检出优惠字段' }}
          </Badge>
          <Badge :variant="sourcePreview.has_hr_fields ? 'secondary' : 'outline'" class="text-[10px]">
            {{ sourcePreview.has_hr_fields ? '含 H&R 字段' : '未检出 H&R 字段' }}
          </Badge>
        </div>

        <div
          v-if="showMissingPromoBanner"
          class="flex items-start gap-2 rounded-xl border border-amber-500/40 bg-amber-500/12 px-3 py-2.5 text-xs text-amber-800 dark:text-amber-200"
        >
          <AlertTriangle class="mt-0.5 h-4 w-4 shrink-0" />
          <span>
            当前站点返回结果未包含优惠字段，且你已启用优惠过滤；系统将按「缺优惠字段策略：{{ PT_MISSING_PROMO_LABELS[missingPromoPolicy] }}」自动处理，避免误计下载流量。
          </span>
        </div>

        <div v-if="sourcePreview.items.length === 0" class="text-xs text-[hsl(var(--muted-foreground))]">
          站点连通正常，但当前返回列表为空。
        </div>
        <div v-else class="space-y-1.5">
          <div
            v-for="item in sourcePreview.items"
            :key="item.guid_hash"
            class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[hsl(var(--border)/0.65)] bg-[hsl(var(--card))] px-3 py-2 text-xs"
          >
            <div class="min-w-0 flex-1">
              <div class="truncate font-medium text-[hsl(var(--foreground))]" :title="item.title">
                {{ item.title }}
              </div>
              <div class="mt-0.5 flex flex-wrap items-center gap-1.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                <span>{{ formatPtBytes(item.size_bytes) }}</span>
                <span v-if="item.seeders !== null">做种 {{ item.seeders }}</span>
                <span
                  class="inline-flex items-center rounded-full border px-1.5 py-0.2 text-[10px]"
                  :class="promoBadgeClass(item.promo)"
                >
                  {{ PT_PROMO_BADGE_LABELS[item.promo] || item.promo }}
                </span>
                <span
                  v-if="item.is_hr"
                  class="inline-flex items-center rounded-full bg-rose-500/15 px-1.5 py-0.2 text-[10px] font-medium text-rose-700 dark:text-rose-300"
                >
                  H&R
                </span>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- 模式 B：跨源聚合搜种与一键按类型推种 -->
    <div v-else class="space-y-4">
      <div class="flex flex-wrap items-center gap-2">
        <Input
          v-model="searchQuery"
          placeholder="输入片名、剧名或英文关键词，例如：沙丘 / 庆余年"
          class="h-9 min-w-[200px] flex-1 text-xs"
          @keyup.enter="handleSearch"
        />
        <select
          v-model="searchSourceId"
          class="h-9 rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 text-xs text-[hsl(var(--foreground))]"
        >
          <option value="">全部已启用站点（{{ enabledSources.length }}）</option>
          <option v-for="s in enabledSources" :key="s.id" :value="s.id">
            {{ s.name }}
          </option>
        </select>
        <Button type="button" size="sm" :disabled="searching || enabledSources.length === 0" @click="handleSearch">
          <Loader2 v-if="searching" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
          <Search v-else class="mr-1.5 h-3.5 w-3.5" />
          开始搜种
        </Button>
      </div>

      <div class="flex flex-wrap items-center justify-between gap-2 text-xs">
        <label class="flex items-center gap-2 text-[hsl(var(--muted-foreground))] cursor-pointer select-none">
          <input v-model="acceptedOnly" type="checkbox" class="rounded border-[hsl(var(--border))]" />
          仅显示通过画质与保号规则的候选种子
        </label>
        <span class="text-[11px] text-[hsl(var(--muted-foreground))]">
          结果按「合规优先 → 画质顺位 → 综合评分」自动排序
        </span>
      </div>

      <div
        v-if="enabledSources.length === 0"
        class="rounded-xl border border-amber-500/35 bg-amber-500/10 px-3.5 py-2.5 text-xs text-amber-800 dark:text-amber-200"
      >
        尚未启用任何站点源，请先在主面板添加并启用 RSS 或 Torznab 站点源。
      </div>

      <div
        v-if="searchError"
        class="rounded-xl border border-destructive/35 bg-destructive/10 px-3.5 py-2.5 text-xs text-destructive"
      >
        {{ searchError }}
      </div>

      <div
        v-if="searchSourceErrors.length > 0"
        class="space-y-1 rounded-xl border border-amber-500/35 bg-amber-500/10 px-3.5 py-2.5 text-xs text-amber-800 dark:text-amber-200"
      >
        <div class="font-medium">部分站点源抓取异常：</div>
        <div v-for="(err, idx) in searchSourceErrors" :key="idx">
          {{ resolveSourceName(err.source_id) }}：{{ err.message }}
        </div>
      </div>

      <div v-if="searching" class="flex items-center justify-center gap-2 py-12 text-xs text-[hsl(var(--muted-foreground))]">
        <Loader2 class="h-4 w-4 animate-spin" />
        正在跨站聚合检索并执行画质与保号评分...
      </div>

      <div
        v-else-if="searchItems.length === 0"
        class="rounded-xl border border-dashed border-[hsl(var(--border))] py-10 text-center text-xs text-[hsl(var(--muted-foreground))]"
      >
        输入关键词后点击「开始搜种」，或留空关键词直接拉取各站点最新候选。
      </div>

      <div v-else class="overflow-x-auto rounded-xl border border-[hsl(var(--border)/0.8)]">
        <table class="w-full min-w-[680px] border-collapse text-left text-xs">
          <thead class="bg-[hsl(var(--muted)/0.45)] text-[11px] text-[hsl(var(--muted-foreground))]">
            <tr>
              <th class="px-3 py-2.5 font-medium">候选种子与保号标记</th>
              <th class="px-3 py-2.5 font-medium">画质 / 评分</th>
              <th class="px-3 py-2.5 font-medium">体积 / 做种</th>
              <th class="px-3 py-2.5 font-medium">推送分类</th>
              <th class="px-3 py-2.5 text-right font-medium">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-[hsl(var(--border)/0.55)]">
            <tr v-for="item in searchItems" :key="item.guid_hash" class="hover:bg-[hsl(var(--muted)/0.2)]">
              <td class="max-w-[290px] px-3 py-2.5">
                <div class="truncate font-medium text-[hsl(var(--foreground))]" :title="item.title">
                  {{ item.title }}
                </div>
                <div class="mt-1 flex flex-wrap items-center gap-1 text-[10px]">
                  <span class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[hsl(var(--muted-foreground))]">
                    {{ resolveSourceName(item.source_id) }}
                  </span>
                  <span
                    class="rounded border px-1.5 py-0.5"
                    :class="promoBadgeClass(item.promo)"
                  >
                    {{ PT_PROMO_BADGE_LABELS[item.promo] || item.promo }}
                  </span>
                  <span
                    v-if="item.is_hr"
                    class="inline-flex items-center gap-0.5 rounded bg-rose-500/15 px-1.5 py-0.5 font-medium text-rose-700 dark:text-rose-300"
                  >
                    <ShieldAlert class="h-2.5 w-2.5" />
                    H&R
                  </span>
                  <span
                    v-if="item.episode"
                    class="rounded bg-sky-500/12 px-1.5 py-0.5 font-mono text-sky-700 dark:text-sky-300"
                  >
                    {{ item.episode }}
                  </span>
                  <span
                    v-if="item.accepted"
                    class="inline-flex items-center gap-0.5 rounded bg-emerald-500/12 px-1.5 py-0.5 text-emerald-700 dark:text-emerald-300"
                  >
                    <CheckCircle2 class="h-2.5 w-2.5" />
                    合规优选
                  </span>
                </div>
                <div v-if="item.reject_reason" class="mt-1 text-[11px] text-amber-700 dark:text-amber-300">
                  已拦截：{{ item.reject_reason }}
                </div>
              </td>
              <td class="whitespace-nowrap px-3 py-2.5">
                <div class="font-medium text-[hsl(var(--foreground))]">
                  {{ PT_TIER_LABELS[item.tier] || item.tier || '未识别' }}
                </div>
                <div class="text-[11px] text-[hsl(var(--muted-foreground))]">评分 {{ item.score }}</div>
              </td>
              <td class="whitespace-nowrap px-3 py-2.5">
                <div class="text-[hsl(var(--foreground))]">{{ formatPtBytes(item.size_bytes) }}</div>
                <div class="text-[11px] text-[hsl(var(--muted-foreground))]">
                  做种 {{ item.seeders ?? '—' }} / 下载 {{ item.leechers ?? '—' }}
                </div>
              </td>
              <td class="whitespace-nowrap px-3 py-2.5">
                <select
                  v-model="pushCategories[item.guid_hash]"
                  class="h-7 rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-[11px] text-[hsl(var(--foreground))]"
                >
                  <option v-for="[catVal, catLabel] in mediaCategoryEntries" :key="catVal" :value="catVal">
                    {{ catLabel }}
                  </option>
                </select>
              </td>
              <td class="whitespace-nowrap px-3 py-2.5 text-right">
                <Button
                  type="button"
                  size="sm"
                  class="h-7 px-2.5 text-[11px]"
                  :disabled="!canRun || !item.accepted || pushingGuidHash === item.guid_hash"
                  @click="handlePushCandidate(item)"
                >
                  <Loader2 v-if="pushingGuidHash === item.guid_hash" class="mr-1 h-3 w-3 animate-spin" />
                  <Download v-else class="mr-1 h-3 w-3" />
                  推送至 qB
                </Button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <template #footer>
      <Button type="button" variant="outline" size="sm" @click="handleClose">关闭</Button>
      <Button
        v-if="mode === 'source'"
        type="button"
        size="sm"
        :disabled="!canWrite"
        @click="handleSaveSource"
      >
        保存站点源
      </Button>
    </template>
  </BaseModal>
</template>
