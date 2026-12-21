<script setup lang="ts">
import BaseModal from '@/components/ui/BaseModal.vue'
import { computed, reactive, ref, watch } from 'vue'
import { BarChart3, Flame, FolderOpen, Loader2, Magnet, Plus, Radio, Rss, X } from 'lucide-vue-next'
import { useSearchRequest } from '@/lib/searchRequest'
import { useModalLeaveGuard } from '@/lib/useModalLeaveGuard'
import { fetchResourceSearchSources, enableBuiltinSources } from '@/api/resourceSearch'
import { useAuthStore } from '@/stores/auth'
import { TASK_WRITE } from '@/constants/permissions'
import { createDoubanSub, pullMoviePilotSubs } from '@/api/extensionsHub'
import { createKeywordSub, createRssSub, createTmdbSub, fetchOfflineTasks, type OfflineCapableAccount } from '@/api/opsCenter'
import { createMagnetSubscription } from '@/api/magnetTelegram'
import Cloud115DirPickerDialog from '@/components/business/drive/Cloud115DirPickerDialog.vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'

export type SubscriptionSourceType = 'douban' | 'keyword' | 'rss' | 'tmdb' | 'magnet' | 'moviepilot'

const props = defineProps<{
  open: boolean
  initialSource?: SubscriptionSourceType | 'all'
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'created', source: SubscriptionSourceType): void
}>()

const { toast } = useToast()

const SOURCE_TYPES: Array<{ key: SubscriptionSourceType; label: string; desc: string; icon: any }> = [
  { key: 'douban', label: '豆瓣片单/榜单', desc: '想看/在看/看过、公开豆列与热门榜', icon: Rss },
  { key: 'keyword', label: '关键词搜源', desc: '按关键词与画质匹配网盘资源', icon: Flame },
  { key: 'rss', label: 'RSS 片单发现', desc: '提取 RSS/Atom 片名联动网盘搜源', icon: Rss },
  { key: 'tmdb', label: 'TMDB 榜单', desc: '热门高分、List 或演员作品集', icon: BarChart3 },
  { key: 'magnet', label: '115 磁力订阅', desc: '定时搜磁力去重提交 115 离线', icon: Magnet },
  { key: 'moviepilot', label: 'MoviePilot 拉取', desc: '拉取 MP 订阅并转为本站追剧', icon: Radio },
]

const DOUBAN_SOURCE_OPTIONS = [
  { value: 'user_wish', label: '豆瓣用户「想看」', subLabel: '豆瓣用户 ID / 主页链接', subPlaceholder: '如 12345678 或 https://www.douban.com/people/xxx/' },
  { value: 'user_do', label: '豆瓣用户「在看」', subLabel: '豆瓣用户 ID / 主页链接', subPlaceholder: '如 12345678' },
  { value: 'user_collect', label: '豆瓣用户「看过」', subLabel: '豆瓣用户 ID / 主页链接', subPlaceholder: '如 12345678' },
  { value: 'doulist', label: '豆瓣片单 / 豆列', subLabel: '片单豆列 ID / 链接', subPlaceholder: '如 123456789 或 https://www.douban.com/doulist/123456789/' },
  { value: 'movie_hot', label: '豆瓣热门电影榜', subLabel: '子分类', subPlaceholder: '全部 / 华语 / 欧美 / 日本' },
  { value: 'tv_hot', label: '豆瓣热门剧集榜', subLabel: '子分类', subPlaceholder: '热门 / 国产剧 / 美剧 / 日剧 / 韩剧' },
  { value: 'tv_variety_show', label: '豆瓣热门综艺榜', subLabel: '子分类', subPlaceholder: '综合 / 国内 / 国外' },
  { value: 'movie_top250', label: '豆瓣电影 Top250', subLabel: '子分类', subPlaceholder: '全部' },
]
const DOUBAN_SOURCE_MAP = Object.fromEntries(DOUBAN_SOURCE_OPTIONS.map((o) => [o.value, o]))

const MAGNET_SOURCE_OPTIONS: Array<{ key: string; label: string }> = [
  { key: 'mikan', label: '蜜柑动漫（内置免配）' },
  { key: 'tg_web', label: 'Telegram 公开频道' },
  { key: 'net', label: '内置聚合' },
  { key: 'torznab', label: 'Torznab' },
  { key: 'magnet_rss', label: '磁力 RSS' },
  { key: 'pansou', label: 'PanSou' },
  { key: 'tg_user', label: 'TG 频道' },
  { key: 'juying', label: '聚影 (jying.top)' },
  { key: 're0', label: 'RE0 (re0.me)' },
]

const selectedSource = ref<SubscriptionSourceType>('douban')
const submitting = ref(false)
const offlineAccounts = ref<OfflineCapableAccount[]>([])
const sourceStatusMap = ref<Record<string, { enabled: boolean; configured: boolean; monitoredCount: number }>>({})
const auth = useAuthStore()
const directNetwork = ref(false)
const loadingSources = ref(false)
const sourceRequest = useSearchRequest(() => { loadingSources.value = false })

function closeModal() {
  sourceRequest.cancel()
  emit('close')
}

const doubanForm = reactive({
  name: '',
  main_category: 'user_wish',
  sub_category: '',
  top_n: 20,
  min_rating: 0,
  auto_create_task: true,
})

const keywordForm = reactive({
  name: '',
  keywordsText: '',
  excludeText: '',
  qualityText: '4K,2160p',
  drive_type: '',
  auto_create_task: true,
})

const rssForm = reactive({
  name: '',
  feed_url: '',
  include_regex: '',
  exclude_regex: '',
  auto_create_task: true,
})

const tmdbForm = reactive({
  name: '',
  kind: 'discover' as 'discover' | 'list' | 'person',
  media_type: 'tv' as 'tv' | 'movie' | 'all',
  target_id: '',
  min_vote: 7.5,
  top_n: 10,
  auto_create_task: true,
})

const magnetForm = reactive({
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

const mpForm = reactive({
  base_url: '',
  api_token: '',
})

const dirPicker = reactive<{ open: boolean; accountId: number | null; accountName: string }>({
  open: false,
  accountId: null,
  accountName: '',
})

const currentDoubanSource = computed(() => DOUBAN_SOURCE_MAP[doubanForm.main_category] || DOUBAN_SOURCE_OPTIONS[0])

function handleDoubanCategoryChange() {
  if (doubanForm.main_category.startsWith('movie_') || doubanForm.main_category.startsWith('tv_')) {
    if (!doubanForm.sub_category || /^\d+$/.test(doubanForm.sub_category) || doubanForm.sub_category.includes('douban.com')) {
      doubanForm.sub_category = doubanForm.main_category === 'tv_hot' ? '热门' : '全部'
    }
  } else if (doubanForm.sub_category === '全部' || doubanForm.sub_category === '热门') {
    doubanForm.sub_category = ''
  }
}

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
  magnetForm.source_keys
    .filter((k) => !sourceAvailabilityHint(k).ready)
    .map((k) => MAGNET_SOURCE_OPTIONS.find((o) => o.key === k)?.label || k),
)

function toggleMagnetSource(key: string) {
  const idx = magnetForm.source_keys.indexOf(key)
  if (idx >= 0) magnetForm.source_keys.splice(idx, 1)
  else magnetForm.source_keys.push(key)
}

async function ensureMagnetMeta(enable = false) {
  const req = sourceRequest.start()
  loadingSources.value = true
  try {
    const [result, offlineResp] = await Promise.all([
      enable ? enableBuiltinSources(req.signal) : fetchResourceSearchSources(req.signal).then(data => ({ data, keys: [] })),
      fetchOfflineTasks(req.signal).catch(() => ({ items: [], accounts: [] })),
    ])
    if (!req.current() || !props.open || selectedSource.value !== 'magnet') return
    const srcResp = result.data
    directNetwork.value = srcResp.sources.some(s => s.key === 'tg_web' && s.proxy_mode === 'direct')
    if (enable) magnetForm.source_keys = [...new Set([...magnetForm.source_keys, ...result.keys])]
    offlineAccounts.value = offlineResp.accounts || []
    const stMap: Record<string, { enabled: boolean; configured: boolean; monitoredCount: number }> = {}
    for (const s of srcResp.sources || []) {
      stMap[s.key] = {
        enabled: Boolean(s.enabled),
        configured: s.configured !== undefined ? Boolean(s.configured) : Boolean(s.server || s.token),
        monitoredCount: Number(s.tg_monitored_chats_count || 0),
      }
    }
    sourceStatusMap.value = stMap
  } catch (err) {
    if (!req.ignore(err) && enable) toast.error('未能启用全部搜索源，请检查设置')
  } finally {
    if (req.current()) loadingSources.value = false
  }
}

function openMagnetDirPicker() {
  const preferredName = magnetForm.account_name.trim()
  const enabled115 = offlineAccounts.value.filter((a) => String(a.drive_type || '').toLowerCase() === '115')
  let chosen: OfflineCapableAccount | undefined
  if (preferredName) {
    chosen = offlineAccounts.value.find((a) => a.name === preferredName)
    if (!chosen) {
      toast.error(`未找到已启用的账号「${preferredName}」`)
      return
    }
  } else {
    chosen = enabled115[0] || offlineAccounts.value[0]
  }
  if (!chosen) {
    toast.error('请先在「网盘 → 网盘账号」启用并登录 115 网盘账号后再选择目录')
    return
  }
  dirPicker.accountId = chosen.id
  dirPicker.accountName = chosen.name
  dirPicker.open = true
}

async function handleSubmit() {
  if (submitting.value) return
  submitting.value = true
  try {
    if (selectedSource.value === 'douban') {
      if (!doubanForm.name.trim()) {
        toast.error('请填写订阅名称')
        return
      }
      if (!doubanForm.sub_category.trim()) {
        toast.error(`请填写${currentDoubanSource.value.subLabel}`)
        return
      }
      await createDoubanSub({
        ...doubanForm,
        name: doubanForm.name.trim(),
        sub_category: doubanForm.sub_category.trim(),
      })
      doubanForm.name = ''
      if (!doubanForm.main_category.startsWith('movie_') && !doubanForm.main_category.startsWith('tv_')) {
        doubanForm.sub_category = ''
      }
      toast.success('已创建豆瓣订阅')
    } else if (selectedSource.value === 'keyword') {
      const keywords = keywordForm.keywordsText.split(/[\r\n,，、]+/).map((s) => s.trim()).filter(Boolean)
      if (!keywordForm.name.trim() || !keywords.length) {
        toast.error('请填写订阅名称和至少一个关键词')
        return
      }
      await createKeywordSub({
        name: keywordForm.name.trim(),
        keywords,
        exclude: keywordForm.excludeText.split(/[,，\n]+/).map((s) => s.trim()).filter(Boolean),
        quality: keywordForm.qualityText.split(/[,，\n]+/).map((s) => s.trim()).filter(Boolean),
        drive_types: keywordForm.drive_type ? [keywordForm.drive_type] : [],
        auto_create_task: keywordForm.auto_create_task,
      })
      keywordForm.name = ''
      keywordForm.keywordsText = ''
      toast.success('已创建关键词订阅')
    } else if (selectedSource.value === 'rss') {
      if (!rssForm.name.trim() || !rssForm.feed_url.trim()) {
        toast.error('请填写名称和 RSS / Atom 地址')
        return
      }
      await createRssSub({
        name: rssForm.name.trim(),
        feed_url: rssForm.feed_url.trim(),
        include_regex: rssForm.include_regex.trim() || undefined,
        exclude_regex: rssForm.exclude_regex.trim() || undefined,
        auto_create_task: rssForm.auto_create_task,
      })
      rssForm.name = ''
      rssForm.feed_url = ''
      rssForm.include_regex = ''
      toast.success('已创建 RSS 片单订阅')
    } else if (selectedSource.value === 'tmdb') {
      if (!tmdbForm.name.trim()) {
        toast.error('请填写订阅名称')
        return
      }
      if (tmdbForm.kind !== 'discover' && !tmdbForm.target_id.trim()) {
        toast.error(`请填写 ${tmdbForm.kind === 'list' ? 'List ID' : 'Person ID'}`)
        return
      }
      const tmdbParams: Record<string, any> = {}
      if (tmdbForm.kind === 'list') {
        tmdbParams.list_id = tmdbForm.target_id.trim()
      } else if (tmdbForm.kind === 'person') {
        tmdbParams.person_id = Number(tmdbForm.target_id.trim()) || tmdbForm.target_id.trim()
      }
      await createTmdbSub({
        name: tmdbForm.name.trim(),
        kind: tmdbForm.kind,
        media_type: tmdbForm.media_type,
        params: tmdbParams,
        min_vote: tmdbForm.min_vote,
        top_n: tmdbForm.top_n,
        auto_create_task: tmdbForm.auto_create_task,
      })
      tmdbForm.name = ''
      tmdbForm.target_id = ''
      toast.success('已创建 TMDB 订阅')
    } else if (selectedSource.value === 'magnet') {
      if (!magnetForm.keyword.trim()) {
        toast.error('请填写搜索关键词')
        return
      }
      await createMagnetSubscription({
        name: magnetForm.name.trim() || magnetForm.keyword.trim(),
        keyword: magnetForm.keyword.trim(),
        source_keys: magnetForm.source_keys.length ? [...magnetForm.source_keys] : ['torznab', 'magnet_rss'],
        include_regex: magnetForm.include_regex.trim(),
        exclude_regex: magnetForm.exclude_regex.trim(),
        min_size_mb: Number(magnetForm.min_size_mb) || 0,
        max_size_mb: Number(magnetForm.max_size_mb) || 0,
        savepath: magnetForm.savepath.trim() || '/离线下载',
        account_name: magnetForm.account_name.trim(),
        max_per_run: Number(magnetForm.max_per_run) || 5,
        ad_filter_enabled: true,
      })
      magnetForm.name = ''
      magnetForm.keyword = ''
      magnetForm.include_regex = ''
      magnetForm.exclude_regex = ''
      toast.success('已创建 115 磁力订阅')
    } else if (selectedSource.value === 'moviepilot') {
      if (!mpForm.base_url.trim() || !mpForm.api_token.trim()) {
        toast.error('请填写 MoviePilot 地址和 API Token')
        return
      }
      const res = await pullMoviePilotSubs({
        base_url: mpForm.base_url.trim(),
        api_token: mpForm.api_token.trim(),
      })
      if (res.ok) {
        toast.success(res.message)
      } else {
        toast.error(res.message || '拉取 MoviePilot 订阅失败')
        return
      }
    }

    emit('created', selectedSource.value)
    closeModal()
  } catch (e) {
    toast.error(extractErrorMessage(e, '操作失败'))
  } finally {
    submitting.value = false
  }
}

// 切换来源不会清空其他页的填写内容，所有来源一起比较。
const snapshot = () => JSON.stringify({ doubanForm, keywordForm, rssForm, tmdbForm, magnetForm, mpForm })
const initialForm = ref('')
const isDirty = computed(() => props.open && snapshot() !== initialForm.value)

watch(() => props.open, (open) => {
  initialForm.value = open ? snapshot() : ''
  if (open && props.initialSource && props.initialSource !== 'all') selectedSource.value = props.initialSource
}, { immediate: true, flush: 'sync' })

const requestClose = useModalLeaveGuard(isDirty, closeModal)

watch([() => props.open, selectedSource], ([open, source]) => {
  sourceRequest.cancel()
  sourceStatusMap.value = {}
  directNetwork.value = false
  if (open && source === 'magnet') void ensureMagnetMeta()
}, { immediate: true, flush: 'sync' })
</script>

<template>
  <BaseModal
    :open="open"
    hide-header
    width="max-w-2xl"
    aria-label="新建订阅"
    @close="requestClose"
  >
        <!-- 顶栏 -->
        <div class="modal-header flex items-center justify-between gap-3 px-5 py-4 sm:px-6">
          <div class="flex min-w-0 items-center gap-3">
            <span class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-[hsl(var(--primary)/0.12)] text-[hsl(var(--primary))]">
              <Plus class="h-4.5 w-4.5" />
            </span>
            <div class="min-w-0">
              <h3 class="text-base font-semibold text-[hsl(var(--foreground))]">新建订阅</h3>
              <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
                选择上游发现来源，命中新片后可自动匹配网盘资源或提交 115 离线
              </p>
            </div>
          </div>
          <button
            type="button"
            class="flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-[hsl(var(--muted-foreground))] transition hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))] cursor-pointer"
            aria-label="关闭"
            @click="requestClose"
          >
            <X class="h-4 w-4" />
          </button>
        </div>

        <!-- 内容区 -->
        <div class="flex-1 overflow-y-auto px-5 py-4 sm:px-6 space-y-4">
          <!-- 来源选择网格 -->
          <div class="grid grid-cols-2 gap-2 sm:grid-cols-3">
            <button
              v-for="item in SOURCE_TYPES"
              :key="item.key"
              type="button"
              class="flex flex-col items-start rounded-xl border p-2.5 text-left transition cursor-pointer"
              :class="
                selectedSource === item.key
                  ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.1)]'
                  : 'border-[hsl(var(--border)/0.75)] bg-[hsl(var(--background)/0.6)] hover:border-[hsl(var(--primary)/0.45)]'
              "
              @click="selectedSource = item.key"
            >
              <div class="flex items-center gap-1.5 text-xs font-semibold text-[hsl(var(--foreground))]">
                <component :is="item.icon" class="h-3.5 w-3.5 text-[hsl(var(--primary))]" />
                <span>{{ item.label }}</span>
              </div>
              <p class="mt-0.5 line-clamp-1 text-[10.5px] text-[hsl(var(--muted-foreground))]">{{ item.desc }}</p>
            </button>
          </div>

          <!-- 1. 豆瓣 -->
          <div v-if="selectedSource === 'douban'" class="modal-inset rounded-2xl p-4 space-y-3 text-xs">
            <div class="grid gap-3 sm:grid-cols-2">
              <div class="space-y-1">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">订阅名称</label>
                <Input v-model="doubanForm.name" placeholder="例如：我的豆瓣想看" />
              </div>
              <div class="space-y-1">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">来源类型</label>
                <select
                  v-model="doubanForm.main_category"
                  class="h-9 w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs"
                  @change="handleDoubanCategoryChange"
                >
                  <option v-for="opt in DOUBAN_SOURCE_OPTIONS" :key="opt.value" :value="opt.value">
                    {{ opt.label }}
                  </option>
                </select>
              </div>
              <div class="space-y-1 sm:col-span-2">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">{{ currentDoubanSource.subLabel }}</label>
                <Input v-model="doubanForm.sub_category" :placeholder="currentDoubanSource.subPlaceholder" />
              </div>
              <div class="space-y-1">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">拉取前 N 条</label>
                <Input v-model.number="doubanForm.top_n" type="number" min="1" max="100" />
              </div>
              <div class="space-y-1">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">最低评分（0 不限）</label>
                <Input v-model.number="doubanForm.min_rating" type="number" step="0.1" min="0" max="10" />
              </div>
            </div>
            <label class="inline-flex items-center gap-2 cursor-pointer">
              <ToggleSwitch v-model="doubanForm.auto_create_task" />
              <span>命中新片自动创建追剧任务并触发搜源</span>
            </label>
          </div>

          <!-- 2. 关键词 -->
          <div v-else-if="selectedSource === 'keyword'" class="modal-inset rounded-2xl p-4 space-y-3 text-xs">
            <div class="grid gap-3 sm:grid-cols-2">
              <div class="space-y-1">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">订阅名称</label>
                <Input v-model="keywordForm.name" placeholder="如：4K 高分剧集" />
              </div>
              <div class="space-y-1">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">关键词（逗号或换行分隔）</label>
                <textarea
                  v-model="keywordForm.keywordsText"
                  rows="2"
                  aria-label="关键词"
                  placeholder="如：沙丘, 三体"
                  class="min-h-15 max-h-40 w-full resize-y field-sizing-content rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background)/0.82)] px-3.5 py-2 text-sm focus-visible:outline-[hsl(var(--ring))]"
                />
              </div>
              <div class="space-y-1">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">排除词（可选）</label>
                <Input v-model="keywordForm.excludeText" placeholder="抢先版, TC" />
              </div>
              <div class="space-y-1">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">画质偏好</label>
                <Input v-model="keywordForm.qualityText" placeholder="4K, 2160p" />
              </div>
            </div>
            <label class="inline-flex items-center gap-2 cursor-pointer">
              <ToggleSwitch v-model="keywordForm.auto_create_task" />
              <span>匹配到网盘资源后自动创建追剧任务</span>
            </label>
          </div>

          <!-- 3. RSS 片单发现 -->
          <div v-else-if="selectedSource === 'rss'" class="modal-inset rounded-2xl p-4 space-y-3 text-xs">
            <div class="rounded-xl border border-amber-500/35 bg-amber-500/10 px-3 py-2 text-[11px] text-amber-700 dark:text-amber-300">
              定位说明：本类型为「RSS/Atom 影视片单发现源」，仅提取条目片名并联动网盘搜索源转存，<strong>不支持 BT/PT 种子直下或对接 qBittorrent/Transmission</strong>；如需磁力 RSS 自动提交 115 离线，请切换到上方「115 磁力订阅」。
            </div>
            <div class="grid gap-3 sm:grid-cols-2">
              <div class="space-y-1">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">订阅名称</label>
                <Input v-model="rssForm.name" placeholder="如：新番更新片单" />
              </div>
              <div class="space-y-1">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">包含正则（可选）</label>
                <Input v-model="rssForm.include_regex" placeholder="2160p|4K" />
              </div>
              <div class="space-y-1 sm:col-span-2">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">RSS / Atom URL</label>
                <Input v-model="rssForm.feed_url" placeholder="https://example.com/rss.xml" />
              </div>
            </div>
            <label class="inline-flex items-center gap-2 cursor-pointer">
              <ToggleSwitch v-model="rssForm.auto_create_task" />
              <span>提取片名后自动创建追剧任务</span>
            </label>
          </div>

          <!-- 4. TMDB 榜单 -->
          <div v-else-if="selectedSource === 'tmdb'" class="modal-inset rounded-2xl p-4 space-y-3 text-xs">
            <div class="grid gap-3 sm:grid-cols-2">
              <div class="space-y-1">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">订阅名称</label>
                <Input v-model="tmdbForm.name" placeholder="如：高分新剧榜" />
              </div>
              <div class="space-y-1">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">发现类型</label>
                <select v-model="tmdbForm.kind" class="h-9 w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs">
                  <option value="discover">热门 / 高分条件发现</option>
                  <option value="list">公开片单 (List ID)</option>
                  <option value="person">演员 / 导演作品集 (Person ID)</option>
                </select>
              </div>
              <div class="space-y-1">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">媒体类型</label>
                <select v-model="tmdbForm.media_type" class="h-9 w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs">
                  <option value="tv">剧集</option>
                  <option value="movie">电影</option>
                  <option value="all">全部</option>
                </select>
              </div>
              <div v-if="tmdbForm.kind !== 'discover'" class="space-y-1">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">{{ tmdbForm.kind === 'list' ? 'TMDB List ID' : 'TMDB Person ID' }}</label>
                <Input v-model="tmdbForm.target_id" placeholder="如 12345" />
              </div>
              <div v-else class="space-y-1">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">最低评分</label>
                <Input v-model.number="tmdbForm.min_vote" type="number" step="0.1" />
              </div>
            </div>
            <label class="inline-flex items-center gap-2 cursor-pointer">
              <ToggleSwitch v-model="tmdbForm.auto_create_task" />
              <span>命中新片自动创建追剧任务并进入自动搜源</span>
            </label>
          </div>

          <!-- 5. 115 磁力订阅 -->
          <div v-else-if="selectedSource === 'magnet'" class="modal-inset rounded-2xl p-4 space-y-3 text-xs">
            <div class="grid gap-3 sm:grid-cols-2">
              <div class="space-y-1">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">订阅名称（留空同关键词）</label>
                <Input v-model="magnetForm.name" placeholder="如：新番 4K 磁力" />
              </div>
              <div class="space-y-1">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">搜索关键词（必填）</label>
                <Input v-model="magnetForm.keyword" placeholder="如：胆大党" />
              </div>
              <div class="space-y-1">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">包含正则（可选）</label>
                <Input v-model="magnetForm.include_regex" placeholder="2160p|4K|简繁" />
              </div>
              <div class="space-y-1">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">排除正则（可选）</label>
                <Input v-model="magnetForm.exclude_regex" placeholder="抢先|TC|广告" />
              </div>
              <div class="space-y-1">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">115 保存目录</label>
                <div class="flex items-center gap-1.5">
                  <Input v-model="magnetForm.savepath" placeholder="/离线下载" class="min-w-0 flex-1" />
                  <Button type="button" variant="outline" size="sm" class="h-9 shrink-0 px-2.5" @click="openMagnetDirPicker">
                    <FolderOpen class="h-3.5 w-3.5" />
                  </Button>
                </div>
              </div>
              <div class="space-y-1">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">指定 115 账号名（留空自动）</label>
                <Input v-model="magnetForm.account_name" placeholder="留空按优先级自动选择" />
              </div>
              <div class="space-y-1">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">最小体积 MB（0 不限）</label>
                <Input v-model.number="magnetForm.min_size_mb" type="number" min="0" />
              </div>
              <div class="space-y-1">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">单次最多提交条数</label>
                <Input v-model.number="magnetForm.max_per_run" type="number" min="1" max="50" />
              </div>
            </div>

            <div class="space-y-1.5">
              <div class="flex flex-wrap items-center gap-1.5">
                <span class="text-[11px] text-[hsl(var(--muted-foreground))]">磁力来源：</span>
                <button
                  v-for="opt in MAGNET_SOURCE_OPTIONS"
                  :key="opt.key"
                  type="button"
                  class="inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-[11px] transition cursor-pointer"
                  :class="
                    magnetForm.source_keys.includes(opt.key)
                      ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.1)] font-medium text-[hsl(var(--primary))]'
                      : 'border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))] hover:border-[hsl(var(--primary)/0.5)]'
                  "
                  :title="sourceAvailabilityHint(opt.key).tip"
                  @click="toggleMagnetSource(opt.key)"
                >
                  <span class="h-1.5 w-1.5 shrink-0 rounded-full" :class="sourceAvailabilityHint(opt.key).dotCls" />
                  <span>{{ opt.label }}</span>
                </button>
              </div>
              <div class="flex flex-wrap items-center gap-2">
                <Button v-if="auth.permissions.includes(TASK_WRITE)" type="button" size="sm" variant="outline"
                  :disabled="loadingSources" @click="ensureMagnetMeta(true)">一键启用内置免配源</Button>
                <span>{{ directNetwork ? '启用蜜柑和内置聚合' : '启用蜜柑和 Telegram 公开频道' }}</span>
                <RouterLink v-if="directNetwork" class="underline" to="/settings?section=system&sub=network">去配置出站代理 →</RouterLink>
              </div>
              <div
                v-if="unreadySelectedSources.length"
                class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-500/35 bg-amber-500/10 px-2.5 py-1.5 text-[11px] text-amber-800 dark:text-amber-200"
              >
                <span>尚未启用或未配凭据：{{ unreadySelectedSources.join('、') }}（执行时自动跳过）。</span>
                <RouterLink
                  to="/settings?section=engines&sub=search"
                  class="shrink-0 font-semibold underline underline-offset-2"
                >
                  去启用配置 →
                </RouterLink>
              </div>
            </div>
          </div>

          <!-- 6. MoviePilot 拉取 -->
          <div v-else-if="selectedSource === 'moviepilot'" class="modal-inset rounded-2xl p-4 space-y-3 text-xs">
            <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
              拉取已有 MoviePilot 实例的订阅列表至下方统一表格，支持一键转为本站网盘追剧任务；API Token 可在 MoviePilot「设定 → 基础 → API_TOKEN」查看。
            </p>
            <div class="grid gap-3 sm:grid-cols-2">
              <div class="space-y-1">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">MoviePilot 地址</label>
                <Input v-model="mpForm.base_url" placeholder="http://192.168.1.10:3000" />
              </div>
              <div class="space-y-1">
                <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">API Token</label>
                <Input v-model="mpForm.api_token" type="password" placeholder="API Token" />
              </div>
            </div>
          </div>
        </div>

        <!-- 底栏 -->
        <div class="modal-footer flex items-center justify-end gap-2 px-5 py-3.5 sm:px-6">
          <Button variant="outline" size="sm" class="rounded-full" @click="requestClose">取消</Button>
          <Button size="sm" class="rounded-full" :disabled="submitting" @click="handleSubmit">
            <Loader2 v-if="submitting" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
            <Plus v-else class="mr-1.5 h-3.5 w-3.5" />
            {{ selectedSource === 'moviepilot' ? '立即拉取订阅' : '创建订阅' }}
          </Button>
        </div>
  </BaseModal>

  <Cloud115DirPickerDialog
      :open="dirPicker.open"
      :account-id="dirPicker.accountId"
      :account-name="dirPicker.accountName"
      :initial-path="magnetForm.savepath || '/'"
      title="选择磁力订阅 115 保存目录"
      @update:open="(v: boolean) => { dirPicker.open = v }"
      @select="(p: string) => { magnetForm.savepath = p }"
    />
</template>
