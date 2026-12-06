<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { Filter, FolderOpen, Magnet, Play, Plus, RefreshCw, ShieldAlert, Trash2 } from 'lucide-vue-next'
import { http } from '@/api/http'
import { fetchOfflineTasks, type OfflineCapableAccount } from '@/api/opsCenter'
import Cloud115DirPickerDialog from '@/components/business/drive/Cloud115DirPickerDialog.vue'
import {
  createMagnetSubscription,
  deleteMagnetSubscription,
  fetchMagnetPresets,
  fetchMagnetSubscriptions,
  fetchOfflineAdFilterConfig,
  runMagnetSubscription,
  runOfflineAdFilter,
  saveOfflineAdFilterConfig,
  updateMagnetSubscription,
  type MagnetPreset,
  type MagnetSubscriptionItem,
  type OfflineAdFilterRunResult,
} from '@/api/magnetTelegram'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { useToast } from '@/composables/useToast'
import { formatTime } from '@/lib/monitorOrganize'

defineProps<{ canWrite: boolean }>()

const { toast } = useToast()
const loading = ref(false)
const presets = ref<MagnetPreset[]>([])
const subs = ref<MagnetSubscriptionItem[]>([])
const offlineAccounts = ref<OfflineCapableAccount[]>([])
const dirPicker = reactive<{
  open: boolean
  target: 'sub' | 'ad'
  accountId: number | null
  accountName: string
  initialPath: string
}>({
  open: false,
  target: 'ad',
  accountId: null,
  accountName: '',
  initialPath: '/',
})

function openCloudDirPicker(target: 'sub' | 'ad') {
  const preferredName = String(target === 'sub' ? newSub.account_name : adForm.testAccount).trim()
  const enabled115 = offlineAccounts.value.filter((a) => String(a.drive_type || '').toLowerCase() === '115')
  let chosen: OfflineCapableAccount | undefined
  if (preferredName) {
    chosen = offlineAccounts.value.find((a) => a.name === preferredName)
    if (!chosen) {
      toast.error(`未找到已启用的账号「${preferredName}」`, {
        description: '请先在「网盘 → 网盘账号」启用并登录该 115 网盘账号后再选择目录',
      })
      return
    }
  } else {
    chosen = enabled115[0] || offlineAccounts.value[0]
  }
  if (!chosen) {
    toast.error('请先启用并登录 115 网盘账号后再选择云盘目录', {
      description: '当前没有已启用的 115 网盘账号，请先前往「网盘 → 网盘账号」启用并登录',
    })
    return
  }
  dirPicker.target = target
  dirPicker.accountId = chosen.id
  dirPicker.accountName = chosen.name
  dirPicker.initialPath = target === 'sub' ? (newSub.savepath || '/') : (adForm.testDir || '/')
  dirPicker.open = true
}

function handleCloudDirSelected(path: string) {
  if (dirPicker.target === 'sub') {
    newSub.savepath = path
  } else {
    adForm.testDir = path
  }
}
const savingSource = ref<string | null>(null)
const runningSubId = ref<string | null>(null)
const savingAdCfg = ref(false)
const runningAdFilter = ref(false)
const adRunResult = ref<OfflineAdFilterRunResult | null>(null)

const torznabForm = reactive({ enabled: false, server: '', token: '' })
const magnetRssForm = reactive({ enabled: false, server: '' })

const sourceStatusMap = ref<Record<string, { enabled: boolean; configured: boolean; monitoredCount: number }>>({})

function sourceAvailabilityHint(key: string): { ready: boolean; dotCls: string; tip: string } {
  const st = sourceStatusMap.value[key]
  if (!st) return { ready: true, dotCls: 'bg-slate-400', tip: '状态未知' }
  if (!st.enabled) return { ready: false, dotCls: 'bg-slate-400', tip: '该搜索源尚未在「系统设置 → 资源搜索」启用' }
  if (!st.configured && ['tg_user', 'juying', 're0', 'torznab', 'magnet_rss'].includes(key)) {
    return { ready: false, dotCls: 'bg-amber-500', tip: '该搜索源已启用但缺少凭据/地址配置' }
  }
  if (key === 'tg_user' && st.monitoredCount === 0) {
    return { ready: true, dotCls: 'bg-amber-500', tip: 'TG 个人号已启用（若模式为「仅监控频道」需至少勾选 1 个频道）' }
  }
  return { ready: true, dotCls: 'bg-emerald-500', tip: '已启用并就绪' }
}

const unreadySelectedSources = computed(() =>
  newSub.source_keys
    .filter((k) => !sourceAvailabilityHint(k).ready)
    .map((k) => MAGNET_SOURCE_OPTIONS.find((o) => o.key === k)?.label || k),
)

const MAGNET_SOURCE_OPTIONS: Array<{ key: string; label: string }> = [
  { key: 'torznab', label: 'Torznab' },
  { key: 'magnet_rss', label: '磁力 RSS' },
  { key: 'pansou', label: 'PanSou' },
  { key: 'tg_user', label: 'TG 频道' },
  { key: 'juying', label: '聚影 (jying.top)' },
  { key: 're0', label: 'RE0 (re0.me)' },
]

const newSub = reactive({
  name: '',
  keyword: '',
  source_keys: ['torznab', 'magnet_rss', 'pansou'] as string[],
  include_regex: '',
  exclude_regex: '',
  min_size_mb: 0,
  max_size_mb: 0,
  savepath: '/离线下载',
  account_name: '',
  max_per_run: 5,
})

function toggleNewSubSource(key: string) {
  const idx = newSub.source_keys.indexOf(key)
  if (idx >= 0) newSub.source_keys.splice(idx, 1)
  else newSub.source_keys.push(key)
}

const adForm = reactive({
  enabled: true,
  blockedExtensionsText: '',
  blockedKeywordsText: '',
  customRegexesText: '',
  min_video_size_mb: 50,
  delete_small_txt: true,
  small_txt_max_kb: 256,
  remove_empty_dirs: true,
  testDir: '/离线下载',
  testAccount: '',
})

async function loadAll() {
  loading.value = true
  try {
    const [pList, sList, adCfg, srcResp, offlineResp] = await Promise.all([
      fetchMagnetPresets(),
      fetchMagnetSubscriptions(),
      fetchOfflineAdFilterConfig(),
      http.get<{
        sources: Array<{
          key: string
          enabled: boolean
          configured?: boolean
          server?: string | null
          token?: string | null
          tg_monitored_chats_count?: number | null
        }>
      }>(
        '/resource-search/sources',
      ),
      fetchOfflineTasks().catch(() => ({ items: [], accounts: [] })),
    ])
    presets.value = pList
    subs.value = sList
    offlineAccounts.value = offlineResp.accounts || []
    adForm.enabled = adCfg.enabled
    adForm.blockedExtensionsText = (adCfg.blocked_extensions || []).join(', ')
    adForm.blockedKeywordsText = (adCfg.blocked_keywords || []).join(', ')
    adForm.customRegexesText = (adCfg.custom_regexes || []).join('\n')
    adForm.min_video_size_mb = adCfg.min_video_size_mb
    adForm.delete_small_txt = adCfg.delete_small_txt
    adForm.small_txt_max_kb = adCfg.small_txt_max_kb
    adForm.remove_empty_dirs = adCfg.remove_empty_dirs

    const sources = srcResp.data?.sources || []
    const stMap: Record<string, { enabled: boolean; configured: boolean; monitoredCount: number }> = {}
    for (const s of sources) {
      stMap[s.key] = {
        enabled: Boolean(s.enabled),
        configured: s.configured !== undefined ? Boolean(s.configured) : Boolean(s.server || s.token),
        monitoredCount: Number(s.tg_monitored_chats_count || 0),
      }
    }
    sourceStatusMap.value = stMap
    const tz = sources.find((s) => s.key === 'torznab')
    if (tz) {
      torznabForm.enabled = Boolean(tz.enabled)
      torznabForm.server = String(tz.server || '')
    }
    const rss = sources.find((s) => s.key === 'magnet_rss')
    if (rss) {
      magnetRssForm.enabled = Boolean(rss.enabled)
      magnetRssForm.server = String(rss.server || '')
    }
  } catch {
    toast.error('加载磁力订阅与广告过滤配置失败')
  } finally {
    loading.value = false
  }
}

function applyPreset(p: MagnetPreset) {
  if (p.kind === 'torznab') {
    torznabForm.server = p.url
    torznabForm.enabled = true
    toast.success(`已填入 ${p.name} 模板，请补充 API Key 后保存`)
  } else {
    const cur = magnetRssForm.server
      .split(/[\r\n,;]+/)
      .map((s) => s.trim())
      .filter(Boolean)
    if (!cur.includes(p.url)) cur.push(p.url)
    magnetRssForm.server = cur.join('\n')
    magnetRssForm.enabled = true
    toast.success(`已追加 ${p.name} 到磁力 RSS 源，请点击保存`)
  }
}

async function saveSearchSource(key: 'torznab' | 'magnet_rss') {
  savingSource.value = key
  try {
    const payload =
      key === 'torznab'
        ? { enabled: torznabForm.enabled, server: torznabForm.server.trim(), ...(torznabForm.token ? { token: torznabForm.token.trim() } : {}) }
        : { enabled: magnetRssForm.enabled, server: magnetRssForm.server.trim() }
    await http.patch(`/resource-search/sources/${key}`, payload)
    toast.success(`已保存 ${key === 'torznab' ? 'Torznab' : '磁力 RSS'} 搜索源`)
  } catch {
    // 全局拦截器提示
  } finally {
    savingSource.value = null
  }
}

async function handleCreateSub() {
  if (!newSub.keyword.trim()) {
    toast.error('请输入搜索关键词')
    return
  }
  try {
    await createMagnetSubscription({
      name: newSub.name.trim() || newSub.keyword.trim(),
      keyword: newSub.keyword.trim(),
      source_keys: newSub.source_keys.length ? [...newSub.source_keys] : ['torznab', 'magnet_rss'],
      include_regex: newSub.include_regex.trim(),
      exclude_regex: newSub.exclude_regex.trim(),
      min_size_mb: Number(newSub.min_size_mb) || 0,
      max_size_mb: Number(newSub.max_size_mb) || 0,
      savepath: newSub.savepath.trim() || '/离线下载',
      account_name: newSub.account_name.trim(),
      max_per_run: Number(newSub.max_per_run) || 5,
      ad_filter_enabled: true,
    })
    newSub.name = ''
    newSub.keyword = ''
    newSub.include_regex = ''
    newSub.exclude_regex = ''
    toast.success('磁力订阅已创建')
    await loadAll()
  } catch {
    // 拦截器提示
  }
}

async function handleToggleSub(item: MagnetSubscriptionItem, enabled: boolean) {
  try {
    await updateMagnetSubscription(item.id, { enabled })
    item.enabled = enabled
  } catch {
    // 拦截器提示
  }
}

async function handleRunSub(item: MagnetSubscriptionItem, dryRun: boolean) {
  runningSubId.value = item.id
  try {
    const res = await runMagnetSubscription(item.id, dryRun)
    toast.success(
      dryRun
        ? `预演完成：候选 ${res.total_candidates} 条，匹配 ${res.matched_count} 条`
        : `执行完成：匹配 ${res.matched_count} 条，提交 115 离线 ${res.submitted_count} 条`,
    )
    if (!dryRun) await loadAll()
  } catch {
    // 拦截器提示
  } finally {
    runningSubId.value = null
  }
}

async function handleDeleteSub(subId: string) {
  if (!window.confirm('确定删除该磁力订阅吗？')) return
  try {
    await deleteMagnetSubscription(subId)
    toast.success('已删除磁力订阅')
    await loadAll()
  } catch {
    // 拦截器提示
  }
}

async function handleSaveAdFilter() {
  savingAdCfg.value = true
  try {
    await saveOfflineAdFilterConfig({
      enabled: adForm.enabled,
      blocked_extensions: adForm.blockedExtensionsText
        .split(/[\r\n,;，；]+/)
        .map((s) => s.trim())
        .filter(Boolean),
      blocked_keywords: adForm.blockedKeywordsText
        .split(/[\r\n,;，；]+/)
        .map((s) => s.trim())
        .filter(Boolean),
      custom_regexes: adForm.customRegexesText
        .split(/\r?\n/)
        .map((s) => s.trim())
        .filter(Boolean),
      min_video_size_mb: Number(adForm.min_video_size_mb) || 0,
      delete_small_txt: adForm.delete_small_txt,
      small_txt_max_kb: Number(adForm.small_txt_max_kb) || 256,
      remove_empty_dirs: adForm.remove_empty_dirs,
    })
    toast.success('115 离线广告过滤规则已保存（离线完成后自动生效）')
  } catch {
    // 拦截器提示
  } finally {
    savingAdCfg.value = false
  }
}

async function handleRunAdFilter(dryRun: boolean) {
  if (!dryRun && !window.confirm(`确定立即清理「${adForm.testDir}」目录下命中规则的广告文件吗？`)) return
  runningAdFilter.value = true
  try {
    const res = await runOfflineAdFilter({
      account_name: adForm.testAccount.trim() || undefined,
      save_dir: adForm.testDir.trim() || '/离线下载',
      dry_run: dryRun,
    })
    adRunResult.value = res
    toast.success(res.message)
  } catch {
    // 拦截器提示
  } finally {
    runningAdFilter.value = false
  }
}

onMounted(() => void loadAll())
</script>

<template>
  <div class="space-y-5">
    <!-- 1. 磁力搜索源配置（Torznab / 磁力 RSS） -->
    <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 space-y-4">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div>
          <div class="flex items-center gap-2 text-sm font-semibold">
            <Magnet class="h-4 w-4 text-primary" />
            磁力搜索源配置（Torznab / 磁力 RSS，全局搜索与自动订阅共用）
          </div>
          <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
            Torznab 用于对接自建 Prowlarr / Jackett 聚合索引站，磁力 RSS 用于直接订阅公开动漫/影视种子源，配置后可供下方自动订阅与全局搜索使用。
          </p>
        </div>
        <Button size="sm" variant="outline" :disabled="loading" @click="loadAll">
          <RefreshCw class="mr-1.5 h-3.5 w-3.5" :class="loading ? 'animate-spin' : ''" />
          刷新
        </Button>
      </div>

      <div class="flex flex-wrap gap-1.5">
        <span class="text-[11px] text-[hsl(var(--muted-foreground))] self-center mr-1">快捷预设：</span>
        <button
          v-for="p in presets"
          :key="p.id"
          type="button"
          class="rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/40 px-2.5 py-1 text-[11px] hover:border-primary hover:text-primary transition"
          :title="p.note"
          @click="applyPreset(p)"
        >
          + {{ p.name }}
        </button>
      </div>

      <div class="grid gap-4 md:grid-cols-2">
        <!-- Torznab -->
        <div class="rounded-lg border border-[hsl(var(--border))]/70 p-3 space-y-2.5">
          <div class="flex items-center justify-between">
            <span class="text-xs font-semibold">Torznab 磁力源（Prowlarr / Jackett）</span>
            <ToggleSwitch v-model="torznabForm.enabled" :disabled="!canWrite" />
          </div>
          <Input v-model="torznabForm.server" placeholder="http://127.0.0.1:9696/1/api" class="text-xs" />
          <Input v-model="torznabForm.token" type="password" placeholder="API Key（留空保持不变）" class="text-xs" />
          <Button size="sm" :disabled="!canWrite || savingSource === 'torznab'" @click="saveSearchSource('torznab')">
            保存 Torznab
          </Button>
        </div>

        <!-- Magnet RSS -->
        <div class="rounded-lg border border-[hsl(var(--border))]/70 p-3 space-y-2.5">
          <div class="flex items-center justify-between">
            <span class="text-xs font-semibold">磁力 RSS 聚合源（支持多行地址与 {q} 关键词占位）</span>
            <ToggleSwitch v-model="magnetRssForm.enabled" :disabled="!canWrite" />
          </div>
          <textarea
            v-model="magnetRssForm.server"
            rows="3"
            placeholder="https://share.dmhy.org/topics/rss/rss.xml?keyword={q}"
            class="w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 py-1.5 font-mono text-xs"
          />
          <Button size="sm" :disabled="!canWrite || savingSource === 'magnet_rss'" @click="saveSearchSource('magnet_rss')">
            保存磁力 RSS
          </Button>
        </div>
      </div>
    </div>

    <!-- 2. 磁力搜索订阅列表 -->
    <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 space-y-4">
      <div
        v-if="!loading && !offlineAccounts.length"
        class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-500/35 bg-amber-500/8 px-3.5 py-2 text-xs text-amber-800 dark:text-amber-200"
      >
        <span>当前未检测到已启用的 115 网盘账号，启用并登录后即可自动提交离线及一键可视化选目录。</span>
        <RouterLink
          to="/drives"
          class="inline-flex shrink-0 items-center rounded-lg border border-amber-500/40 bg-[hsl(var(--background)/0.85)] px-2.5 py-1 text-[11px] font-medium text-amber-800 transition hover:bg-amber-500/15 dark:text-amber-200"
        >
          前往启用 115 →
        </RouterLink>
      </div>
      <div>
        <div class="text-sm font-semibold">115 磁力搜索自动订阅（每 30 分钟自动巡检去重提交离线）</div>
        <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
          按关键词定期检索已启用的磁力源，通过包含/排除正则与最小体积过滤后自动去重提交 115 离线；建议先点「预演」确认命中结果再正式执行。
        </p>
      </div>
      <div class="grid gap-2 sm:grid-cols-4">
        <Input v-model="newSub.name" placeholder="订阅名称（如：新番 4K）" class="text-xs" />
        <Input v-model="newSub.keyword" placeholder="搜索关键词（必填）" class="text-xs" />
        <Input v-model="newSub.include_regex" placeholder="包含正则（如 2160p|4K|简繁）" class="text-xs" />
        <Input v-model="newSub.exclude_regex" placeholder="排除正则（如 抢先|TC|广告）" class="text-xs" />
        <div class="flex items-center gap-1.5">
          <Input v-model="newSub.savepath" placeholder="115 保存目录（默认 /离线下载）" class="min-w-0 flex-1 text-xs" />
          <Button
            type="button"
            variant="outline"
            size="sm"
            class="h-9 shrink-0 px-2 text-xs"
            title="打开 115 云盘目录选择保存路径"
            @click="openCloudDirPicker('sub')"
          >
            <FolderOpen class="h-3.5 w-3.5" />
          </Button>
        </div>
        <Input v-model="newSub.account_name" placeholder="指定 115 账号名（留空自动选）" class="text-xs" />
        <Input v-model.number="newSub.min_size_mb" type="number" placeholder="最小体积 MB（0 不限）" class="text-xs" />
        <Button size="sm" :disabled="!canWrite" @click="handleCreateSub">
          <Plus class="mr-1 h-3.5 w-3.5" />
          新建磁力订阅
        </Button>
      </div>
      <div class="space-y-1.5 text-xs">
        <div class="flex flex-wrap items-center gap-1.5">
          <span class="text-[11px] text-[hsl(var(--muted-foreground))]">磁力来源：</span>
          <button
            v-for="opt in MAGNET_SOURCE_OPTIONS"
            :key="'msub-' + opt.key"
            type="button"
            class="inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-[11px] transition cursor-pointer"
            :class="
              newSub.source_keys.includes(opt.key)
                ? 'border-primary bg-primary/10 font-medium text-primary'
                : 'border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))] hover:border-primary/50'
            "
            :title="sourceAvailabilityHint(opt.key).tip"
            @click="toggleNewSubSource(opt.key)"
          >
            <span class="h-1.5 w-1.5 rounded-full shrink-0" :class="sourceAvailabilityHint(opt.key).dotCls" />
            <span>{{ opt.label }}</span>
          </button>
        </div>
        <div
          v-if="unreadySelectedSources.length"
          class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-500/35 bg-amber-500/10 px-2.5 py-1.5 text-[11px] text-amber-800 dark:text-amber-200"
        >
          <span>所选来源尚未启用或未配置凭据：{{ unreadySelectedSources.join('、') }}（订阅执行时将自动跳过）。</span>
          <a
            href="/settings?section=resource_search"
            class="shrink-0 font-semibold underline underline-offset-2 hover:opacity-80"
          >
            前往启用配置 →
          </a>
        </div>
      </div>

      <div v-if="!subs.length" class="py-8 text-center text-xs text-[hsl(var(--muted-foreground))]">
        暂无磁力搜索订阅，先在上方配置 Torznab / 磁力 RSS 后创建一条订阅即可自动追更至 115 离线。
      </div>
      <div v-else class="overflow-x-auto">
        <table class="w-full text-xs">
          <thead class="bg-[hsl(var(--muted))]/50 text-left text-[11px] text-[hsl(var(--muted-foreground))]">
            <tr>
              <th class="px-3 py-2">订阅</th>
              <th class="px-3 py-2">过滤规则</th>
              <th class="px-3 py-2">保存目录</th>
              <th class="px-3 py-2">最近执行</th>
              <th class="px-3 py-2">启用</th>
              <th class="px-3 py-2 text-right">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-[hsl(var(--border))]/60">
            <tr v-for="item in subs" :key="item.id">
              <td class="px-3 py-2">
                <div class="font-medium">{{ item.name }}</div>
                <div class="text-[11px] text-[hsl(var(--muted-foreground))]">关键词：{{ item.keyword }} · 累计提交 {{ item.submitted_count }}</div>
              </td>
              <td class="px-3 py-2 font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
                <div v-if="item.include_regex">+ {{ item.include_regex }}</div>
                <div v-if="item.exclude_regex">- {{ item.exclude_regex }}</div>
                <div v-if="item.min_size_mb > 0 || item.max_size_mb > 0">{{ item.min_size_mb }}~{{ item.max_size_mb || '∞' }} MB</div>
              </td>
              <td class="px-3 py-2 font-mono text-[11px]">{{ item.savepath }}</td>
              <td class="px-3 py-2 text-[11px] text-[hsl(var(--muted-foreground))]">
                <div>{{ item.last_run_at ? formatTime(item.last_run_at) : '未运行' }}</div>
                <div v-if="item.last_error" class="text-destructive truncate max-w-[180px]" :title="item.last_error">{{ item.last_error }}</div>
              </td>
              <td class="px-3 py-2">
                <ToggleSwitch :model-value="item.enabled" :disabled="!canWrite" @update:model-value="(v: boolean) => handleToggleSub(item, v)" />
              </td>
              <td class="px-3 py-2 text-right whitespace-nowrap space-x-1">
                <Button size="sm" variant="outline" :disabled="runningSubId === item.id" @click="handleRunSub(item, true)">预演</Button>
                <Button size="sm" :disabled="!canWrite || runningSubId === item.id" @click="handleRunSub(item, false)">
                  <Play class="mr-1 h-3 w-3" />执行
                </Button>
                <Button size="sm" variant="ghost" class="text-destructive" :disabled="!canWrite" @click="handleDeleteSub(item.id)">
                  <Trash2 class="h-3.5 w-3.5" />
                </Button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 3. 115 离线广告文件智能过滤 -->
    <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 space-y-4">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div>
          <div class="flex items-center gap-2 text-sm font-semibold">
            <Filter class="h-4 w-4 text-amber-500" />
            115 离线下载广告文件智能过滤（离线完成后、整理入库前自动执行）
          </div>
          <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
            自动识别并清理离线包里夹带的博彩宣传视频、网址快捷方式与过小样本文件，仅作用于离线任务目录，绝不误删正常字幕与 NFO。
          </p>
        </div>
        <div class="flex items-center gap-2 text-xs">
          <span>自动清洗</span>
          <ToggleSwitch v-model="adForm.enabled" :disabled="!canWrite" />
        </div>
      </div>

      <div class="grid gap-3 md:grid-cols-2 text-xs">
        <div class="space-y-1">
          <label class="text-[11px] text-[hsl(var(--muted-foreground))]">拦截扩展名（逗号分隔）</label>
          <Input v-model="adForm.blockedExtensionsText" class="font-mono text-xs" />
        </div>
        <div class="space-y-1">
          <label class="text-[11px] text-[hsl(var(--muted-foreground))]">小体积广告视频阈值（MB，低于此值的视频自动清理，绝不误删字幕/NFO）</label>
          <Input v-model.number="adForm.min_video_size_mb" type="number" class="text-xs" />
        </div>
        <div class="space-y-1 md:col-span-2">
          <label class="text-[11px] text-[hsl(var(--muted-foreground))]">广告文件名关键词黑名单（逗号分隔）</label>
          <textarea
            v-model="adForm.blockedKeywordsText"
            rows="2"
            class="w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 py-1.5 text-xs"
          />
        </div>
        <div class="space-y-1 md:col-span-2">
          <label class="text-[11px] text-[hsl(var(--muted-foreground))]">自定义正则黑名单（每行一条）</label>
          <textarea
            v-model="adForm.customRegexesText"
            rows="2"
            placeholder="例如：^\[?最新地址.*$"
            class="w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 py-1.5 font-mono text-xs"
          />
        </div>
      </div>

      <div class="flex flex-wrap items-center gap-4 text-xs">
        <label class="inline-flex items-center gap-2">
          <ToggleSwitch v-model="adForm.delete_small_txt" :disabled="!canWrite" />
          清理小型 .txt 推广文本（≤ {{ adForm.small_txt_max_kb }} KB）
        </label>
        <label class="inline-flex items-center gap-2">
          <ToggleSwitch v-model="adForm.remove_empty_dirs" :disabled="!canWrite" />
          顺手清理删光后的空广告子目录
        </label>
        <Button size="sm" :disabled="!canWrite || savingAdCfg" @click="handleSaveAdFilter">保存过滤规则</Button>
      </div>

      <div class="flex flex-wrap items-center gap-2 border-t border-[hsl(var(--border))]/60 pt-3">
        <div class="flex items-center gap-1.5">
          <Input v-model="adForm.testDir" placeholder="要扫描的 115 目录，如 /离线下载" class="w-56 sm:w-64 text-xs" />
          <Button
            type="button"
            variant="outline"
            size="sm"
            class="h-9 shrink-0 px-2.5 text-xs"
            title="打开 115 云盘选择要扫描的目录"
            @click="openCloudDirPicker('ad')"
          >
            <FolderOpen class="mr-1 h-3.5 w-3.5" />
            选择目录
          </Button>
        </div>
        <Input v-model="adForm.testAccount" placeholder="115 账号名（留空自动）" class="max-w-[180px] text-xs" />
        <Button size="sm" variant="outline" :disabled="!canWrite || runningAdFilter" @click="handleRunAdFilter(true)">
          <ShieldAlert class="mr-1 h-3.5 w-3.5" />试运行预览（不删文件）
        </Button>
        <Button size="sm" variant="destructive" :disabled="!canWrite || runningAdFilter" @click="handleRunAdFilter(false)">
          立即执行清理
        </Button>
      </div>

      <div v-if="adRunResult" class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/30 p-3 text-xs space-y-1.5">
        <div class="font-medium">{{ adRunResult.message }}</div>
        <ul v-if="adRunResult.items?.length" class="max-h-40 overflow-y-auto space-y-0.5 font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
          <li v-for="it in adRunResult.items" :key="it.fid">
            {{ it.path }} — <span class="text-amber-600 dark:text-amber-400">{{ it.reason }}</span>
          </li>
        </ul>
      </div>
    </div>

    <Cloud115DirPickerDialog
      :open="dirPicker.open"
      :account-id="dirPicker.accountId"
      :account-name="dirPicker.accountName"
      :initial-path="dirPicker.initialPath"
      :title="dirPicker.target === 'sub' ? '选择磁力订阅 115 保存目录' : '选择 115 广告过滤扫描目录'"
      @update:open="(v: boolean) => { dirPicker.open = v }"
      @select="handleCloudDirSelected"
    />
  </div>
</template>
