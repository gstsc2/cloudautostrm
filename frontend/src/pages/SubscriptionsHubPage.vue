<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { Activity, BarChart3, Check, Flame, Inbox, KeyRound, Magnet, Plus, RefreshCw, Rss, Trash2, X } from 'lucide-vue-next'

import {
  approveSubreq,
  checkinHDHiveAccount,
  createDoubanSub,
  createHDHiveAccount,
  createTaskFromMoviePilotSub,
  deleteDoubanSub,
  deleteHDHiveAccount,
  deleteMoviePilotSub,
  fetchDoubanSubs,
  fetchHDHiveAccounts,
  fetchMoviePilotSubs,
  fetchPlaybackRecords,
  fetchPlaybackStats,
  fetchSubreqChannels,
  fetchSubreqRequests,
  pullMoviePilotSubs,
  purgePlaybackRecords,
  rejectSubreq,
  syncDoubanSub,
  triggerPlaybackLogIngest,
  updateSubreqChannel,
  type DoubanSub,
  type HDHiveAccount,
  type MoviePilotSub,
  type PlaybackRecord,
  type PlaybackStats,
  type SubreqChannel,
  type SubreqItem,
} from '@/api/extensionsHub'
import {
  createKeywordSub,
  createRssSub,
  createTmdbSub,
  deleteKeywordSub,
  deleteRssSub,
  deleteTmdbSub,
  fetchKeywordSubs,
  fetchRssSubs,
  fetchTmdbSubs,
  syncKeywordSub,
  syncRssSub,
  syncTmdbSub,
  type KeywordSubscriptionItem,
  type RssSubscriptionItem,
  type TmdbSubscriptionItem,
} from '@/api/opsCenter'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import PageHeader from '@/components/ui/page-header/PageHeader.vue'
import PlaybackQualityTab from '@/components/business/playback/PlaybackQualityTab.vue'
import MagnetSubscriptionsTab from '@/components/business/subscriptions/MagnetSubscriptionsTab.vue'
import { useToast } from '@/composables/useToast'
import { TASK_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatTime } from '@/lib/monitorOrganize'
import { useAuthStore } from '@/stores/auth'

type TabKey = 'playback' | 'quality' | 'magnet' | 'douban' | 'keyword' | 'rss' | 'tmdb' | 'moviepilot' | 'hdhive' | 'subreq'

const TABS: { key: TabKey; label: string; icon: typeof Activity }[] = [
  { key: 'playback', label: '302 播放与遥测', icon: Activity },
  { key: 'quality', label: '播放质量', icon: BarChart3 },
  { key: 'magnet', label: '115 磁力与广告过滤', icon: Magnet },
  { key: 'douban', label: '豆瓣订阅', icon: Rss },
  { key: 'keyword', label: '关键词订阅', icon: Flame },
  { key: 'rss', label: 'RSS 订阅', icon: Rss },
  { key: 'tmdb', label: 'TMDB 榜单', icon: BarChart3 },
  { key: 'moviepilot', label: 'MoviePilot', icon: Rss },
  { key: 'hdhive', label: 'HDHive 账号', icon: KeyRound },
  { key: 'subreq', label: '求片与审批', icon: Inbox },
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

const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const { toast } = useToast()

const activeTab = ref<TabKey>('playback')
const loading = ref(false)
const playbackWindowHours = ref<number>(24)

const playbackRecords = ref<PlaybackRecord[]>([])
const playbackStats = ref<PlaybackStats | null>(null)
const doubanSubs = ref<DoubanSub[]>([])
const keywordSubs = ref<KeywordSubscriptionItem[]>([])
const rssSubs = ref<RssSubscriptionItem[]>([])
const tmdbSubs = ref<TmdbSubscriptionItem[]>([])
const mpSubs = ref<MoviePilotSub[]>([])
const hdhiveAccounts = ref<HDHiveAccount[]>([])
const subreqs = ref<SubreqItem[]>([])
const subreqChannels = ref<SubreqChannel[]>([])

const newKeyword = reactive({
  name: '',
  keywordsText: '',
  excludeText: '',
  qualityText: '4K,2160p',
  drive_type: '',
  auto_create_task: false,
})
const newRss = reactive({
  name: '',
  feed_url: '',
  include_regex: '',
  exclude_regex: '',
  auto_create_task: false,
})
const newTmdb = reactive({
  name: '',
  kind: 'discover' as 'discover' | 'list' | 'person',
  media_type: 'tv' as 'tv' | 'movie' | 'all',
  target_id: '',
  min_vote: 7.5,
  top_n: 10,
  auto_create_task: false,
})

const newDouban = reactive({
  name: '',
  main_category: 'user_wish',
  sub_category: '',
  top_n: 20,
  min_rating: 0,
  auto_create_task: false,
})
const mpPull = reactive({ base_url: '', api_token: '' })
const newHDHive = reactive({ name: '', base_url: 'https://re0.me', access_token: '', client_id: '', auto_unlock_max_points: 50, checkin_enabled: true, checkin_is_gambler: false })

const currentDoubanSource = computed(() => DOUBAN_SOURCE_MAP[newDouban.main_category] || DOUBAN_SOURCE_OPTIONS[0])

const trendPoints = computed(() => playbackStats.value?.trend || [])
const trendMax = computed(() => Math.max(1, ...trendPoints.value.map((p) => p.total)))
const hotItems = computed(() => playbackStats.value?.hot_items || [])
const hotMaxPlays = computed(() => Math.max(1, ...hotItems.value.map((h) => h.plays)))
const clientEntries = computed(() => Object.entries(playbackStats.value?.by_client || {}))
const driveEntries = computed(() => Object.entries(playbackStats.value?.by_drive || {}))

function doubanSourceLabel(cat: string) {
  return DOUBAN_SOURCE_MAP[cat]?.label || cat
}

function handleDoubanCategoryChange() {
  if (newDouban.main_category.startsWith('movie_') || newDouban.main_category.startsWith('tv_')) {
    if (!newDouban.sub_category || /^\d+$/.test(newDouban.sub_category) || newDouban.sub_category.includes('douban.com')) {
      newDouban.sub_category = newDouban.main_category === 'tv_hot' ? '热门' : '全部'
    }
  } else if (newDouban.sub_category === '全部' || newDouban.sub_category === '热门') {
    newDouban.sub_category = ''
  }
}

const playbackPage = ref(1)
const playbackPageSize = ref(50)
const playbackTotal = ref(0)

async function loadTab() {
  loading.value = true
  try {
    if (activeTab.value === 'playback') {
      const [rec, st] = await Promise.all([
        fetchPlaybackRecords({ page: playbackPage.value, pageSize: playbackPageSize.value }),
        fetchPlaybackStats(playbackWindowHours.value, 10),
      ])
      playbackRecords.value = rec.items
      playbackTotal.value = rec.total
      playbackStats.value = st
    } else if (activeTab.value === 'douban') {
      doubanSubs.value = await fetchDoubanSubs()
    } else if (activeTab.value === 'keyword') {
      keywordSubs.value = await fetchKeywordSubs()
    } else if (activeTab.value === 'rss') {
      rssSubs.value = await fetchRssSubs()
    } else if (activeTab.value === 'tmdb') {
      tmdbSubs.value = await fetchTmdbSubs()
    } else if (activeTab.value === 'moviepilot') {
      mpSubs.value = await fetchMoviePilotSubs()
    } else if (activeTab.value === 'hdhive') {
      hdhiveAccounts.value = await fetchHDHiveAccounts()
    } else if (activeTab.value === 'subreq') {
      const [reqs, chs] = await Promise.all([fetchSubreqRequests(), fetchSubreqChannels()])
      subreqs.value = reqs.items
      subreqChannels.value = chs
    }
  } catch (error) {
    toast.error(extractErrorMessage(error, '加载数据失败'))
  } finally {
    loading.value = false
  }
}

function changePlaybackWindow(hours: number) {
  playbackWindowHours.value = hours
  playbackPage.value = 1
  void loadTab()
}

function goPlaybackPage(nextPage: number) {
  const maxPage = Math.max(1, Math.ceil(playbackTotal.value / playbackPageSize.value))
  playbackPage.value = Math.max(1, Math.min(maxPage, nextPage))
  void loadTab()
}

async function handlePurgePlaybackRecords() {
  if (!window.confirm('确定清理 30 天前的历史 302 播放遥测记录吗？')) return
  try {
    const res = await purgePlaybackRecords(30)
    toast.success(`已清理 ${res.deleted} 条历史播放记录`)
    playbackPage.value = 1
    await loadTab()
  } catch (error) {
    toast.error(extractErrorMessage(error, '清理失败'))
  }
}

async function handleCreateDouban() {
  if (!newDouban.name.trim()) return toast.error('请填写订阅名称')
  if (!newDouban.sub_category.trim()) return toast.error(`请填写${currentDoubanSource.value.subLabel}`)
  try {
    await createDoubanSub({
      ...newDouban,
      name: newDouban.name.trim(),
      sub_category: newDouban.sub_category.trim(),
    })
    newDouban.name = ''
    if (!newDouban.main_category.startsWith('movie_') && !newDouban.main_category.startsWith('tv_')) {
      newDouban.sub_category = ''
    }
    toast.success('已创建豆瓣订阅')
    await loadTab()
  } catch (e) {
    toast.error(extractErrorMessage(e, '创建失败'))
  }
}

async function handleSyncDouban(id: number) {
  try {
    const res = await syncDoubanSub(id)
    if (res.ok) toast.success(res.message)
    else toast.error(res.message)
    await loadTab()
  } catch (e) {
    toast.error(extractErrorMessage(e, '同步失败'))
  }
}

async function handleDeleteDouban(id: number) {
  try {
    await deleteDoubanSub(id)
    toast.success('已删除')
    await loadTab()
  } catch (e) {
    toast.error(extractErrorMessage(e, '删除失败'))
  }
}

// --- F-064a/b/c handlers ---
async function handleCreateKeyword() {
  const keywords = newKeyword.keywordsText.split(/[,，\n]+/).map((s) => s.trim()).filter(Boolean)
  if (!newKeyword.name.trim() || !keywords.length) return toast.error('请填写订阅名称和至少一个关键词')
  try {
    await createKeywordSub({
      name: newKeyword.name.trim(),
      keywords,
      exclude: newKeyword.excludeText.split(/[,，\n]+/).map((s) => s.trim()).filter(Boolean),
      quality: newKeyword.qualityText.split(/[,，\n]+/).map((s) => s.trim()).filter(Boolean),
      drive_types: newKeyword.drive_type ? [newKeyword.drive_type] : [],
      auto_create_task: newKeyword.auto_create_task,
    })
    newKeyword.name = ''
    newKeyword.keywordsText = ''
    toast.success('已创建关键词订阅')
    await loadTab()
  } catch (e) {
    toast.error(extractErrorMessage(e, '创建失败'))
  }
}
async function handleSyncKeyword(id: number) {
  try {
    const res = await syncKeywordSub(id)
    if (res.ok) toast.success(`匹配 ${res.matched ?? 0} 条，新建任务 ${res.created_tasks ?? 0} 个`)
    else toast.error(res.error || '同步异常')
    await loadTab()
  } catch (e) {
    toast.error(extractErrorMessage(e, '同步失败'))
  }
}
async function handleDeleteKeyword(id: number) {
  try {
    await deleteKeywordSub(id)
    toast.success('已删除')
    await loadTab()
  } catch (e) {
    toast.error(extractErrorMessage(e, '删除失败'))
  }
}

async function handleCreateRss() {
  if (!newRss.name.trim() || !newRss.feed_url.trim()) return toast.error('请填写名称和 RSS/Atom 订阅地址')
  try {
    await createRssSub({
      name: newRss.name.trim(),
      feed_url: newRss.feed_url.trim(),
      include_regex: newRss.include_regex.trim() || null,
      exclude_regex: newRss.exclude_regex.trim() || null,
      auto_create_task: newRss.auto_create_task,
    })
    newRss.name = ''
    newRss.feed_url = ''
    toast.success('已创建 RSS 订阅')
    await loadTab()
  } catch (e) {
    toast.error(extractErrorMessage(e, '创建失败'))
  }
}
async function handleSyncRss(id: number) {
  try {
    const res = await syncRssSub(id)
    if (res.ok) toast.success(res.not_modified ? '源无更新 (304)' : `新增 ${res.added ?? 0} 条，新建任务 ${res.created_tasks ?? 0} 个`)
    else toast.error(res.error || '抓取失败')
    await loadTab()
  } catch (e) {
    toast.error(extractErrorMessage(e, '抓取失败'))
  }
}
async function handleDeleteRss(id: number) {
  try {
    await deleteRssSub(id)
    toast.success('已删除')
    await loadTab()
  } catch (e) {
    toast.error(extractErrorMessage(e, '删除失败'))
  }
}

async function handleCreateTmdb() {
  if (!newTmdb.name.trim()) return toast.error('请填写 TMDB 订阅名称')
  const params: Record<string, any> = {}
  if (newTmdb.kind === 'list') params.list_id = newTmdb.target_id.trim()
  if (newTmdb.kind === 'person') params.person_id = Number(newTmdb.target_id.trim()) || 0
  try {
    await createTmdbSub({
      name: newTmdb.name.trim(),
      kind: newTmdb.kind,
      media_type: newTmdb.media_type,
      params,
      min_vote: Number(newTmdb.min_vote) || 0,
      top_n: Number(newTmdb.top_n) || 10,
      auto_create_task: newTmdb.auto_create_task,
    })
    newTmdb.name = ''
    newTmdb.target_id = ''
    toast.success('已创建 TMDB 订阅')
    await loadTab()
  } catch (e) {
    toast.error(extractErrorMessage(e, '创建失败'))
  }
}
async function handleSyncTmdb(id: number) {
  try {
    const res = await syncTmdbSub(id)
    if (res.ok) toast.success(`同步 ${res.count ?? 0} 部作品，新建任务 ${res.created_tasks ?? 0} 个`)
    else toast.error(res.error || '同步失败')
    await loadTab()
  } catch (e) {
    toast.error(extractErrorMessage(e, '同步失败'))
  }
}
async function handleDeleteTmdb(id: number) {
  try {
    await deleteTmdbSub(id)
    toast.success('已删除')
    await loadTab()
  } catch (e) {
    toast.error(extractErrorMessage(e, '删除失败'))
  }
}

async function handlePullMP() {
  if (!mpPull.base_url.trim() || !mpPull.api_token.trim()) return toast.error('请填写 MoviePilot 地址与 API Token')
  try {
    const res = await pullMoviePilotSubs({ base_url: mpPull.base_url.trim(), api_token: mpPull.api_token.trim() })
    if (res.ok) toast.success(res.message)
    else toast.error(res.message)
    await loadTab()
  } catch (e) {
    toast.error(extractErrorMessage(e, '拉取失败'))
  }
}

async function handleDeleteMP(id: number) {
  try {
    await deleteMoviePilotSub(id)
    toast.success('已删除')
    await loadTab()
  } catch (e) {
    toast.error(extractErrorMessage(e, '删除失败'))
  }
}

async function handleCreateTaskFromMP(id: number) {
  try {
    const res = await createTaskFromMoviePilotSub(id)
    if (res.ok) toast.success(res.message)
    else toast.error(res.message)
    await loadTab()
  } catch (e) {
    toast.error(extractErrorMessage(e, '创建追剧任务失败'))
  }
}

async function handleIngestPlaybackLogs() {
  try {
    const res = await triggerPlaybackLogIngest()
    toast.success(`采集完成：新增 ${res.ingested} 条播放记录`)
    await loadTab()
  } catch (e) {
    toast.error(extractErrorMessage(e, '采集 302 日志失败'))
  }
}

async function handleCreateHDHive() {
  if (!newHDHive.name.trim()) return toast.error('请填写账号名称')
  try {
    await createHDHiveAccount({
      name: newHDHive.name.trim(),
      base_url: newHDHive.base_url.trim() || 'https://re0.me',
      access_token: newHDHive.access_token.trim() || undefined,
      client_id: newHDHive.client_id.trim() || undefined,
      auto_unlock_max_points: Number(newHDHive.auto_unlock_max_points) || 0,
      checkin_enabled: newHDHive.checkin_enabled,
      checkin_is_gambler: newHDHive.checkin_is_gambler,
    })
    newHDHive.name = ''
    newHDHive.access_token = ''
    newHDHive.client_id = ''
    toast.success('已添加 RE0 / HDHive 账号')
    await loadTab()
  } catch (e) {
    toast.error(extractErrorMessage(e, '添加失败'))
  }
}

async function handleCheckinHDHive(id: number) {
  try {
    const res = await checkinHDHiveAccount(id)
    if (res.ok) toast.success(res.message)
    else toast.error(res.message)
    await loadTab()
  } catch (e) {
    toast.error(extractErrorMessage(e, '签到失败'))
  }
}

async function handleDeleteHDHive(id: number) {
  try {
    await deleteHDHiveAccount(id)
    toast.success('已删除')
    await loadTab()
  } catch (e) {
    toast.error(extractErrorMessage(e, '删除失败'))
  }
}

async function handleToggleChannelAuto(ch: SubreqChannel, val: boolean) {
  try {
    await updateSubreqChannel(ch.channel, { auto_approve: val })
    ch.auto_approve = val
    toast.success(`${ch.channel} 自动审批已${val ? '开启' : '关闭'}`)
  } catch (e) {
    toast.error(extractErrorMessage(e, '更新自动审批设置失败'))
  }
}

async function handleApprove(id: number) {
  try {
    await approveSubreq(id)
    toast.success('已批准求片请求')
    await loadTab()
  } catch (e) {
    toast.error(extractErrorMessage(e, '批准求片失败'))
  }
}

async function handleReject(id: number) {
  try {
    await rejectSubreq(id, '管理员已拒绝')
    toast.info('已拒绝求片请求')
    await loadTab()
  } catch (e) {
    toast.error(extractErrorMessage(e, '拒绝求片失败'))
  }
}

function selectTab(tab: TabKey) {
  activeTab.value = tab
  void loadTab()
}

onMounted(loadTab)
</script>

<template>
  <div class="flex h-full flex-col">
    <PageHeader
      title="订阅与播放中心"
      subtitle="302 播放遥测（趋势 / 热点 / 延迟）、豆瓣片单与榜单订阅、MoviePilot 对接、HDHive 账号与求片审批"
      :icon="Activity"
    >
      <template #actions>
        <div v-if="activeTab === 'playback'" class="inline-flex rounded-full border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--card)/0.7)] p-0.5 text-xs">
          <button
            v-for="opt in [{ h: 24, t: '24小时' }, { h: 168, t: '7天' }, { h: 720, t: '30天' }]"
            :key="opt.h"
            type="button"
            class="rounded-full px-2.5 py-1 transition-all cursor-pointer"
            :class="playbackWindowHours === opt.h ? 'mp-gradient-btn text-[hsl(var(--primary-foreground))] font-semibold' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
            @click="changePlaybackWindow(opt.h)"
          >
            {{ opt.t }}
          </button>
        </div>
        <Button v-if="activeTab === 'playback' && canWrite" variant="outline" size="sm" :disabled="loading" @click="handleIngestPlaybackLogs">
          采集 302 日志
        </Button>
        <Button v-if="activeTab === 'playback' && canWrite" variant="outline" size="sm" :disabled="loading" @click="handlePurgePlaybackRecords">
          清理 30 天前
        </Button>
        <Button variant="outline" size="sm" :disabled="loading" @click="loadTab">
          <RefreshCw class="mr-1.5 h-4 w-4" :class="loading ? 'animate-spin' : ''" />
          刷新
        </Button>
      </template>

      <template #tabs>
        <div class="mp-tabs">
          <button
            v-for="tab in TABS"
            :key="tab.key"
            type="button"
            class="mp-tab"
            :class="{ 'mp-tab--active': activeTab === tab.key }"
            @click="selectTab(tab.key)"
          >
            <component :is="tab.icon" class="h-4 w-4" />
            <span>{{ tab.label }}</span>
          </button>
        </div>
      </template>
    </PageHeader>

    <div class="flex-1 overflow-y-auto px-4 py-6 sm:px-6">
      <div class="mx-auto max-w-7xl space-y-4">
      <!-- T7: 播放质量回流看板（异常/慢响应 Top 20 + 一键去换链） -->
      <template v-if="activeTab === 'quality'">
        <PlaybackQualityTab />
      </template>

      <!-- 302 播放遥测（KPI + 趋势图 + 热点榜 + 明细） -->
      <template v-if="activeTab === 'playback'">
        <div v-if="playbackStats" class="grid grid-cols-2 gap-2 sm:grid-cols-5">
          <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3 py-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">窗口播放次数</div>
            <div class="mt-0.5 text-base font-semibold">{{ playbackStats.total }}</div>
          </div>
          <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3 py-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">缓存命中率</div>
            <div class="mt-0.5 text-base font-semibold">{{ Math.round((playbackStats.cache_hit_rate || 0) * 100) }}%</div>
          </div>
          <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3 py-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">错误数</div>
            <div class="mt-0.5 text-base font-semibold text-rose-600">{{ playbackStats.errors }}</div>
          </div>
          <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3 py-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">平均解析耗时</div>
            <div class="mt-0.5 text-base font-semibold">{{ playbackStats.avg_ms?.resolve ?? 0 }} ms</div>
          </div>
          <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3 py-2">
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">平均总耗时</div>
            <div class="mt-0.5 text-base font-semibold">{{ playbackStats.avg_ms?.total ?? 0 }} ms</div>
          </div>
        </div>

        <!-- 播放趋势 + 热点排行榜 -->
        <div v-if="playbackStats" class="grid gap-4 lg:grid-cols-5">
          <!-- 趋势柱状图 -->
          <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 lg:col-span-3">
            <div class="mb-3 flex items-center justify-between">
              <div class="flex items-center gap-1.5 text-sm font-semibold">
                <BarChart3 class="h-4 w-4 text-[hsl(var(--primary))]" />
                <span>播放趋势（按{{ playbackStats.trend_granularity === 'day' ? '天' : '小时' }}）</span>
              </div>
              <div class="flex items-center gap-3 text-[11px] text-[hsl(var(--muted-foreground))]">
                <span class="inline-flex items-center gap-1"><i class="h-2 w-2 rounded-xs bg-emerald-500" />命中</span>
                <span class="inline-flex items-center gap-1"><i class="h-2 w-2 rounded-xs bg-sky-500/70" />回源</span>
                <span class="inline-flex items-center gap-1"><i class="h-2 w-2 rounded-xs bg-rose-500" />异常</span>
              </div>
            </div>
            <div v-if="!trendPoints.length" class="py-10 text-center text-xs text-[hsl(var(--muted-foreground))]">暂无趋势数据</div>
            <div v-else class="space-y-2">
              <div class="flex h-36 items-end gap-1 overflow-x-auto pb-1">
                <div
                  v-for="pt in trendPoints"
                  :key="pt.bucket"
                  class="group relative flex h-full min-w-[10px] flex-1 flex-col justify-end"
                  :title="`${pt.bucket} · 总计 ${pt.total} 次（命中 ${pt.cache_hits} / 异常 ${pt.errors} / 均耗时 ${pt.avg_total_ms}ms）`"
                >
                  <div
                    class="flex w-full flex-col justify-end overflow-hidden rounded-t-xs bg-[hsl(var(--muted))]/40 transition-all group-hover:opacity-90"
                    :style="{ height: `${Math.max(pt.total ? 8 : 2, Math.round((pt.total / trendMax) * 100))}%` }"
                  >
                    <div
                      v-if="pt.errors"
                      class="w-full bg-rose-500"
                      :style="{ height: `${Math.round((pt.errors / Math.max(1, pt.total)) * 100)}%` }"
                    />
                    <div
                      v-if="pt.total - pt.cache_hits - pt.errors > 0"
                      class="w-full bg-sky-500/75"
                      :style="{ height: `${Math.round(((pt.total - pt.cache_hits - pt.errors) / Math.max(1, pt.total)) * 100)}%` }"
                    />
                    <div
                      v-if="pt.cache_hits"
                      class="w-full bg-emerald-500"
                      :style="{ height: `${Math.round((pt.cache_hits / Math.max(1, pt.total)) * 100)}%` }"
                    />
                  </div>
                </div>
              </div>
              <div class="flex justify-between text-[10px] text-[hsl(var(--muted-foreground))]">
                <span>{{ trendPoints[0]?.bucket }}</span>
                <span>{{ trendPoints[Math.floor(trendPoints.length / 2)]?.bucket }}</span>
                <span>{{ trendPoints[trendPoints.length - 1]?.bucket }}</span>
              </div>
              <div v-if="driveEntries.length || clientEntries.length" class="flex flex-wrap gap-1.5 border-t border-[hsl(var(--border))] pt-2 text-[11px]">
                <span v-for="[k, v] in driveEntries" :key="`d-${k}`" class="rounded bg-[hsl(var(--muted))]/70 px-2 py-0.5">
                  网盘 {{ k }}: <b>{{ v }}</b>
                </span>
                <span v-for="[k, v] in clientEntries" :key="`c-${k}`" class="rounded bg-[hsl(var(--primary))]/10 px-2 py-0.5 text-[hsl(var(--primary))]">
                  端 {{ k }}: <b>{{ v }}</b>
                </span>
              </div>
            </div>
          </div>

          <!-- 热点影片 Top 10 -->
          <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 lg:col-span-2">
            <div class="mb-3 flex items-center gap-1.5 text-sm font-semibold">
              <Flame class="h-4 w-4 text-amber-500" />
              <span>热点影片 Top {{ hotItems.length || 10 }}</span>
            </div>
            <div v-if="!hotItems.length" class="py-10 text-center text-xs text-[hsl(var(--muted-foreground))]">窗口内暂无热点播放影片</div>
            <div v-else class="space-y-2">
              <div v-for="(item, idx) in hotItems" :key="item.title" class="space-y-1 text-xs">
                <div class="flex items-center justify-between gap-2">
                  <div class="flex min-w-0 items-center gap-1.5">
                    <span
                      class="inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-full text-[10px] font-bold"
                      :class="idx < 3 ? 'bg-amber-500/20 text-amber-600' : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'"
                    >
                      {{ idx + 1 }}
                    </span>
                    <span class="truncate font-medium" :title="item.file_path || item.title">{{ item.title }}</span>
                  </div>
                  <span class="shrink-0 font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
                    <b>{{ item.plays }}</b> 次 · {{ item.avg_ms }}ms
                  </span>
                </div>
                <div class="h-1.5 w-full overflow-hidden rounded-full bg-[hsl(var(--muted))]/60">
                  <div
                    class="h-full rounded-full bg-[hsl(var(--primary))]"
                    :style="{ width: `${Math.max(6, Math.round((item.plays / hotMaxPlays) * 100))}%` }"
                  />
                </div>
              </div>
            </div>
          </div>
        </div>

        <div class="overflow-x-auto overflow-hidden rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))]">
          <div v-if="!playbackRecords.length" class="py-12 text-center text-xs text-[hsl(var(--muted-foreground))]">暂无 302 播放记录</div>
          <table v-else class="mp-table w-full text-xs">
            <thead class="bg-[hsl(var(--muted))]/60 text-left text-[hsl(var(--muted-foreground))]">
              <tr>
                <th class="px-3 py-2">时间</th>
                <th class="px-3 py-2">路由 / 影片</th>
                <th class="px-3 py-2">模式 / 网盘</th>
                <th class="px-3 py-2">命中</th>
                <th class="px-3 py-2">总耗时</th>
                <th class="px-3 py-2">状态 / 错误</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="r in playbackRecords" :key="r.id" class="border-t border-[hsl(var(--border))]">
                <td class="px-3 py-2">{{ formatTime(r.created_at) }}</td>
                <td class="max-w-[260px] truncate px-3 py-2 font-mono">{{ r.media_title || r.file_path || r.route }}</td>
                <td class="px-3 py-2">{{ r.proxy_mode }} / {{ r.seed_source_drive || '—' }}</td>
                <td class="px-3 py-2"><span class="pill" :class="r.cache_hit ? 'pill--success' : 'pill--muted'">{{ r.cache_hit ? 'HIT' : 'MISS' }}</span></td>
                <td class="px-3 py-2">{{ r.total_ms }} ms</td>
                <td class="px-3 py-2">{{ r.error_stage ? `${r.error_stage}: ${r.error_reason || ''}` : r.status_code }}</td>
              </tr>
            </tbody>
          </table>
          <div
            v-if="playbackTotal > playbackPageSize"
            class="flex items-center justify-between border-t border-[hsl(var(--border))] px-3 py-2 text-xs text-[hsl(var(--muted-foreground))]"
          >
            <span>共 {{ playbackTotal }} 条 · 第 {{ playbackPage }} / {{ Math.max(1, Math.ceil(playbackTotal / playbackPageSize)) }} 页</span>
            <div class="flex items-center gap-2">
              <Button variant="outline" size="sm" :disabled="playbackPage <= 1 || loading" @click="goPlaybackPage(playbackPage - 1)">上一页</Button>
              <Button variant="outline" size="sm" :disabled="playbackPage * playbackPageSize >= playbackTotal || loading" @click="goPlaybackPage(playbackPage + 1)">下一页</Button>
            </div>
          </div>
        </div>
      </template>

      <!-- 豆瓣订阅（支持：用户想看/在看/看过 + 公开豆列片单 + 分类榜单） -->
      <template v-else-if="activeTab === 'douban'">
        <div v-if="canWrite" class="space-y-2 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3">
          <div class="flex flex-wrap items-end gap-2">
            <div class="space-y-1">
              <label class="text-[11px] text-[hsl(var(--muted-foreground))]">订阅名称</label>
              <Input v-model="newDouban.name" class="w-44" placeholder="例如：我的豆瓣想看" />
            </div>
            <div class="space-y-1">
              <label class="text-[11px] text-[hsl(var(--muted-foreground))]">来源类型</label>
              <select
                v-model="newDouban.main_category"
                class="h-9 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs"
                @change="handleDoubanCategoryChange"
              >
                <option v-for="opt in DOUBAN_SOURCE_OPTIONS" :key="opt.value" :value="opt.value">
                  {{ opt.label }}
                </option>
              </select>
            </div>
            <div class="min-w-[200px] flex-1 space-y-1">
              <label class="text-[11px] text-[hsl(var(--muted-foreground))]">{{ currentDoubanSource.subLabel }}</label>
              <Input v-model="newDouban.sub_category" :placeholder="currentDoubanSource.subPlaceholder" />
            </div>
            <div class="space-y-1">
              <label class="text-[11px] text-[hsl(var(--muted-foreground))]">最低分</label>
              <Input v-model.number="newDouban.min_rating" type="number" step="0.1" class="w-20" />
            </div>
            <div class="flex items-center gap-1.5 pb-2 text-xs">
              <ToggleSwitch v-model="newDouban.auto_create_task" />
              <span>自动建任务</span>
            </div>
            <Button size="sm" @click="handleCreateDouban"><Plus class="mr-1 h-3.5 w-3.5" />新建豆瓣订阅</Button>
          </div>
          <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
            支持三类来源：① 豆瓣用户想看/在看/看过（自动解析官方 RSS 并降级 Rexxar）；② 豆瓣公开片单/豆列（支持直接粘贴豆列链接）；③ 热门电影/剧集/综艺/Top250 榜单。
          </p>
        </div>
        <div class="overflow-x-auto overflow-hidden rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))]">
          <div v-if="!doubanSubs.length" class="py-12 text-center text-xs text-[hsl(var(--muted-foreground))]">暂无豆瓣订阅</div>
          <table v-else class="mp-table w-full text-xs">
            <thead class="bg-[hsl(var(--muted))]/60 text-left text-[hsl(var(--muted-foreground))]">
              <tr>
                <th class="px-3 py-2">名称</th>
                <th class="px-3 py-2">来源类型 / 目标</th>
                <th class="px-3 py-2">Top N / 最低分</th>
                <th class="px-3 py-2">上次同步</th>
                <th class="px-3 py-2 text-right">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="s in doubanSubs" :key="s.id" class="border-t border-[hsl(var(--border))]">
                <td class="px-3 py-2 font-medium">{{ s.name }}</td>
                <td class="px-3 py-2">
                  <span class="pill pill--info mr-1">{{ doubanSourceLabel(s.main_category) }}</span>
                  <span class="font-mono text-[11px]">{{ s.sub_category }}</span>
                </td>
                <td class="px-3 py-2">Top {{ s.top_n }} / ≥ {{ s.min_rating }}</td>
                <td class="px-3 py-2">{{ formatTime(s.last_synced_at) }}</td>
                <td class="px-3 py-2 text-right">
                  <Button variant="ghost" size="sm" @click="handleSyncDouban(s.id)">立即同步</Button>
                  <Button v-if="canWrite" variant="ghost" size="sm" class="text-[hsl(var(--destructive))]" @click="handleDeleteDouban(s.id)">
                    <Trash2 class="h-3.5 w-3.5" />
                  </Button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>

      <!-- F-064a: 关键词订阅 -->
      <template v-else-if="activeTab === 'keyword'">
        <div v-if="canWrite" class="space-y-2 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3">
          <div class="flex flex-wrap items-end gap-2">
            <div class="space-y-1">
              <label class="text-[11px] text-[hsl(var(--muted-foreground))]">订阅名称</label>
              <Input v-model="newKeyword.name" class="w-40" placeholder="如：4K 高分剧集" />
            </div>
            <div class="min-w-[180px] flex-1 space-y-1">
              <label class="text-[11px] text-[hsl(var(--muted-foreground))]">关键词（逗号分隔）</label>
              <Input v-model="newKeyword.keywordsText" placeholder="如：夜曲, 沙丘" />
            </div>
            <div class="space-y-1">
              <label class="text-[11px] text-[hsl(var(--muted-foreground))]">排除词</label>
              <Input v-model="newKeyword.excludeText" class="w-36" placeholder="抢先版,TC" />
            </div>
            <div class="space-y-1">
              <label class="text-[11px] text-[hsl(var(--muted-foreground))]">画质偏好</label>
              <Input v-model="newKeyword.qualityText" class="w-32" placeholder="4K,2160p" />
            </div>
            <div class="flex items-center gap-1.5 pb-2 text-xs">
              <ToggleSwitch v-model="newKeyword.auto_create_task" />
              <span>自动建任务</span>
            </div>
            <Button size="sm" @click="handleCreateKeyword"><Plus class="mr-1 h-3.5 w-3.5" />新建关键词订阅</Button>
          </div>
          <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
            按周期从已启用的网盘搜索源（CloudSaver / PanSou）自动匹配关键词、画质与网盘类型，并支持一键或自动创建追剧任务。
          </p>
        </div>
        <div class="overflow-x-auto overflow-hidden rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))]">
          <div v-if="!keywordSubs.length" class="py-12 text-center text-xs text-[hsl(var(--muted-foreground))]">暂无关键词订阅</div>
          <table v-else class="mp-table w-full text-xs">
            <thead class="bg-[hsl(var(--muted))]/60 text-left text-[hsl(var(--muted-foreground))]">
              <tr>
                <th class="px-3 py-2">名称</th>
                <th class="px-3 py-2">关键词 / 画质</th>
                <th class="px-3 py-2">上次命中 / 状态</th>
                <th class="px-3 py-2 text-right">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="k in keywordSubs" :key="k.id" class="border-t border-[hsl(var(--border))]">
                <td class="px-3 py-2 font-medium">{{ k.name }}</td>
                <td class="px-3 py-2">
                  <span>{{ k.keywords.join('、') }}</span>
                  <span v-if="k.quality.length" class="ml-1.5 text-[10px] text-[hsl(var(--muted-foreground))]">[{{ k.quality.join('/') }}]</span>
                </td>
                <td class="px-3 py-2">
                  <span v-if="k.last_error" class="text-rose-500">{{ k.last_error }}</span>
                  <span v-else>{{ k.last_matches.length }} 条 · {{ formatTime(k.last_run_at) }}</span>
                </td>
                <td class="px-3 py-2 text-right">
                  <Button variant="ghost" size="sm" @click="handleSyncKeyword(k.id)">立即搜索</Button>
                  <Button v-if="canWrite" variant="ghost" size="sm" class="text-[hsl(var(--destructive))]" @click="handleDeleteKeyword(k.id)">
                    <Trash2 class="h-3.5 w-3.5" />
                  </Button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>

      <!-- F-064b: RSS / Atom 订阅（仅片单发现，不支持 BT/PT 直下） -->
      <template v-else-if="activeTab === 'rss'">
        <div class="rounded-xl border border-amber-500/35 bg-amber-500/10 px-3.5 py-2.5 text-xs text-amber-700 dark:text-amber-300">
          定位说明：本功能为「RSS/Atom 影视发现源」，仅提取片名并联动网盘搜索源自动转存，<strong>不支持 BT/PT 种子直下或对接 qBittorrent/Transmission</strong>。
        </div>
        <div v-if="canWrite" class="space-y-2 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3">
          <div class="flex flex-wrap items-end gap-2">
            <div class="space-y-1">
              <label class="text-[11px] text-[hsl(var(--muted-foreground))]">名称</label>
              <Input v-model="newRss.name" class="w-40" placeholder="如：新番更新源" />
            </div>
            <div class="min-w-[220px] flex-1 space-y-1">
              <label class="text-[11px] text-[hsl(var(--muted-foreground))]">RSS / Atom URL</label>
              <Input v-model="newRss.feed_url" placeholder="https://example.com/rss.xml" />
            </div>
            <div class="space-y-1">
              <label class="text-[11px] text-[hsl(var(--muted-foreground))]">包含正则（可选）</label>
              <Input v-model="newRss.include_regex" class="w-36" placeholder="2160p|4K" />
            </div>
            <div class="flex items-center gap-1.5 pb-2 text-xs">
              <ToggleSwitch v-model="newRss.auto_create_task" />
              <span>自动建任务</span>
            </div>
            <Button size="sm" @click="handleCreateRss"><Plus class="mr-1 h-3.5 w-3.5" />新建 RSS 订阅</Button>
          </div>
        </div>
        <div class="overflow-x-auto overflow-hidden rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))]">
          <div v-if="!rssSubs.length" class="py-12 text-center text-xs text-[hsl(var(--muted-foreground))]">暂无 RSS 订阅</div>
          <table v-else class="mp-table w-full text-xs">
            <thead class="bg-[hsl(var(--muted))]/60 text-left text-[hsl(var(--muted-foreground))]">
              <tr>
                <th class="px-3 py-2">名称</th>
                <th class="px-3 py-2">源地址</th>
                <th class="px-3 py-2">上次抓取 / 状态</th>
                <th class="px-3 py-2 text-right">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="r in rssSubs" :key="r.id" class="border-t border-[hsl(var(--border))]">
                <td class="px-3 py-2 font-medium">{{ r.name }}</td>
                <td class="max-w-xs truncate px-3 py-2 font-mono text-[11px]">{{ r.feed_url }}</td>
                <td class="px-3 py-2">
                  <span v-if="r.last_error" class="text-rose-500">{{ r.last_error }}</span>
                  <span v-else>{{ formatTime(r.last_fetched_at) }}</span>
                </td>
                <td class="px-3 py-2 text-right">
                  <Button variant="ghost" size="sm" @click="handleSyncRss(r.id)">立即抓取</Button>
                  <Button v-if="canWrite" variant="ghost" size="sm" class="text-[hsl(var(--destructive))]" @click="handleDeleteRss(r.id)">
                    <Trash2 class="h-3.5 w-3.5" />
                  </Button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>

      <!-- F-064c: TMDB 榜单 / 片单 / 人物订阅 -->
      <template v-else-if="activeTab === 'tmdb'">
        <div v-if="canWrite" class="space-y-2 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3">
          <div class="flex flex-wrap items-end gap-2">
            <div class="space-y-1">
              <label class="text-[11px] text-[hsl(var(--muted-foreground))]">订阅名称</label>
              <Input v-model="newTmdb.name" class="w-40" placeholder="如：高分新剧榜" />
            </div>
            <div class="space-y-1">
              <label class="text-[11px] text-[hsl(var(--muted-foreground))]">类型</label>
              <select v-model="newTmdb.kind" class="h-9 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs">
                <option value="discover">热门/高分条件发现</option>
                <option value="list">公开片单 (List ID)</option>
                <option value="person">演员/导演作品集 (Person ID)</option>
              </select>
            </div>
            <div class="space-y-1">
              <label class="text-[11px] text-[hsl(var(--muted-foreground))]">媒体</label>
              <select v-model="newTmdb.media_type" class="h-9 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs">
                <option value="tv">剧集</option>
                <option value="movie">电影</option>
                <option value="all">全部</option>
              </select>
            </div>
            <div v-if="newTmdb.kind !== 'discover'" class="space-y-1">
              <label class="text-[11px] text-[hsl(var(--muted-foreground))]">{{ newTmdb.kind === 'list' ? 'List ID' : 'Person ID' }}</label>
              <Input v-model="newTmdb.target_id" class="w-32" placeholder="如 12345" />
            </div>
            <div v-else class="space-y-1">
              <label class="text-[11px] text-[hsl(var(--muted-foreground))]">最低评分</label>
              <Input v-model.number="newTmdb.min_vote" type="number" step="0.1" class="w-20" />
            </div>
            <div class="flex items-center gap-1.5 pb-2 text-xs">
              <ToggleSwitch v-model="newTmdb.auto_create_task" />
              <span>自动建任务</span>
            </div>
            <Button size="sm" @click="handleCreateTmdb"><Plus class="mr-1 h-3.5 w-3.5" />新建 TMDB 订阅</Button>
          </div>
        </div>
        <div class="overflow-x-auto overflow-hidden rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))]">
          <div v-if="!tmdbSubs.length" class="py-12 text-center text-xs text-[hsl(var(--muted-foreground))]">暂无 TMDB 订阅</div>
          <table v-else class="mp-table w-full text-xs">
            <thead class="bg-[hsl(var(--muted))]/60 text-left text-[hsl(var(--muted-foreground))]">
              <tr>
                <th class="px-3 py-2">名称</th>
                <th class="px-3 py-2">模式 / 条件</th>
                <th class="px-3 py-2">上次同步 / 状态</th>
                <th class="px-3 py-2 text-right">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="t in tmdbSubs" :key="t.id" class="border-t border-[hsl(var(--border))]">
                <td class="px-3 py-2 font-medium">{{ t.name }}</td>
                <td class="px-3 py-2">
                  <span class="pill pill--info mr-1">{{ t.kind }}</span>
                  <span>{{ t.media_type }} · Top {{ t.top_n }} · ≥{{ t.min_vote }}</span>
                </td>
                <td class="px-3 py-2">
                  <span v-if="t.last_error" class="text-rose-500">{{ t.last_error }}</span>
                  <span v-else>{{ t.last_items.length }} 部 · {{ formatTime(t.last_synced_at) }}</span>
                </td>
                <td class="px-3 py-2 text-right">
                  <Button variant="ghost" size="sm" @click="handleSyncTmdb(t.id)">立即同步</Button>
                  <Button v-if="canWrite" variant="ghost" size="sm" class="text-[hsl(var(--destructive))]" @click="handleDeleteTmdb(t.id)">
                    <Trash2 class="h-3.5 w-3.5" />
                  </Button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>

      <!-- MoviePilot 订阅 -->
      <template v-else-if="activeTab === 'moviepilot'">
        <div v-if="canWrite" class="flex flex-wrap items-center gap-2 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3">
          <Input v-model="mpPull.base_url" class="w-64" placeholder="MoviePilot 地址，如 http://192.168.1.10:3000" />
          <Input v-model="mpPull.api_token" type="password" class="w-56" placeholder="API Token" />
          <Button size="sm" @click="handlePullMP">立即拉取订阅</Button>
        </div>
        <div class="overflow-x-auto overflow-hidden rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))]">
          <div v-if="!mpSubs.length" class="py-12 text-center text-xs text-[hsl(var(--muted-foreground))]">暂无 MoviePilot 订阅记录</div>
          <table v-else class="mp-table w-full text-xs">
            <thead class="bg-[hsl(var(--muted))]/60 text-left text-[hsl(var(--muted-foreground))]">
              <tr>
                <th class="px-3 py-2">标题</th>
                <th class="px-3 py-2">类型 / 季</th>
                <th class="px-3 py-2">TMDB</th>
                <th class="px-3 py-2">状态</th>
                <th class="px-3 py-2 text-right">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="m in mpSubs" :key="m.id" class="border-t border-[hsl(var(--border))]">
                <td class="px-3 py-2 font-medium">{{ m.title }}</td>
                <td class="px-3 py-2">{{ m.media_type }} {{ m.season != null ? `S${m.season}` : '' }}</td>
                <td class="px-3 py-2">{{ m.tmdb_id ?? '—' }}</td>
                <td class="px-3 py-2">
                  <span class="pill pill--info">{{ m.state }}</span>
                  <span v-if="m.linked_task_id" class="ml-1 text-[11px] text-[hsl(var(--muted-foreground))]">#{{ m.linked_task_id }}</span>
                </td>
                <td class="px-3 py-2 text-right">
                  <Button v-if="canWrite && !m.linked_task_id" variant="ghost" size="sm" @click="handleCreateTaskFromMP(m.id)">转追剧任务</Button>
                  <Button v-if="canWrite" variant="ghost" size="sm" class="text-[hsl(var(--destructive))]" @click="handleDeleteMP(m.id)">
                    <Trash2 class="h-3.5 w-3.5" />
                  </Button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>

      <!-- HDHive / RE0 (re0.me) 账号 -->
      <template v-else-if="activeTab === 'hdhive'">
        <div v-if="canWrite" class="flex flex-wrap items-center gap-2 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3">
          <Input v-model="newHDHive.name" class="w-36" placeholder="账号名称" />
          <Input v-model="newHDHive.base_url" class="w-44" placeholder="https://re0.me" />
          <Input v-model="newHDHive.access_token" type="password" class="w-48" placeholder="Cookie 或 OpenAPI Key" />
          <Input v-model="newHDHive.client_id" class="w-44" placeholder="Next-Action ID（Cookie 签到选填）" />
          <Input v-model.number="newHDHive.auto_unlock_max_points" type="number" class="w-24" placeholder="解锁上限" />
          <label class="flex cursor-pointer items-center gap-1 text-xs text-[hsl(var(--muted-foreground))]">
            <input v-model="newHDHive.checkin_is_gambler" type="checkbox" class="rounded" />
            赌狗签到
          </label>
          <Button size="sm" @click="handleCreateHDHive"><Plus class="mr-1 h-3.5 w-3.5" />添加账号</Button>
        </div>
        <div class="overflow-x-auto overflow-hidden rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))]">
          <div v-if="!hdhiveAccounts.length" class="py-12 text-center text-xs text-[hsl(var(--muted-foreground))]">暂无 HDHive 账号</div>
          <table v-else class="mp-table w-full text-xs">
            <thead class="bg-[hsl(var(--muted))]/60 text-left text-[hsl(var(--muted-foreground))]">
              <tr>
                <th class="px-3 py-2">名称</th>
                <th class="px-3 py-2">积分 / 解锁上限</th>
                <th class="px-3 py-2">上次签到</th>
                <th class="px-3 py-2 text-right">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="acc in hdhiveAccounts" :key="acc.id" class="border-t border-[hsl(var(--border))]">
                <td class="px-3 py-2 font-medium">{{ acc.name }}</td>
                <td class="px-3 py-2">{{ acc.points }} / 上限 {{ acc.auto_unlock_max_points }}</td>
                <td class="px-3 py-2">{{ formatTime(acc.last_checkin_at) }} {{ acc.last_checkin_result || '' }}</td>
                <td class="px-3 py-2 text-right">
                  <Button variant="ghost" size="sm" @click="handleCheckinHDHive(acc.id)">签到</Button>
                  <Button v-if="canWrite" variant="ghost" size="sm" class="text-[hsl(var(--destructive))]" @click="handleDeleteHDHive(acc.id)">
                    <Trash2 class="h-3.5 w-3.5" />
                  </Button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>

      <!-- 115 磁力搜索订阅与广告文件过滤 -->
      <template v-else-if="activeTab === 'magnet'">
        <MagnetSubscriptionsTab :can-write="canWrite" />
      </template>

      <!-- 求片通道与审批 -->
      <template v-else-if="activeTab === 'subreq'">
        <div class="grid gap-2 sm:grid-cols-4">
          <div v-for="ch in subreqChannels" :key="ch.channel" class="flex items-center justify-between rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3 py-2 text-xs">
            <div>
              <div class="font-semibold uppercase">{{ ch.channel }}</div>
              <div class="text-[11px] text-[hsl(var(--muted-foreground))]">自动审批</div>
            </div>
            <ToggleSwitch :model-value="ch.auto_approve" :disabled="!canWrite" @update:model-value="(v: boolean) => handleToggleChannelAuto(ch, v)" />
          </div>
        </div>
        <div class="overflow-x-auto overflow-hidden rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))]">
          <div v-if="!subreqs.length" class="py-12 text-center text-xs text-[hsl(var(--muted-foreground))]">暂无求片请求</div>
          <table v-else class="mp-table w-full text-xs">
            <thead class="bg-[hsl(var(--muted))]/60 text-left text-[hsl(var(--muted-foreground))]">
              <tr>
                <th class="px-3 py-2">渠道</th>
                <th class="px-3 py-2">标题</th>
                <th class="px-3 py-2">TMDB</th>
                <th class="px-3 py-2">状态</th>
                <th class="px-3 py-2 text-right">审批</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="q in subreqs" :key="q.id" class="border-t border-[hsl(var(--border))]">
                <td class="px-3 py-2 uppercase">{{ q.channel }}</td>
                <td class="px-3 py-2 font-medium">{{ q.title }} <span v-if="q.year">({{ q.year }})</span></td>
                <td class="px-3 py-2">{{ q.tmdb_id ?? '—' }}</td>
                <td class="px-3 py-2">
                  <span class="pill pill--info">{{ q.status }}</span>
                  <span v-if="q.linked_task_id" class="ml-1 text-[11px] text-emerald-600">任务 #{{ q.linked_task_id }}</span>
                </td>
                <td class="px-3 py-2 text-right">
                  <template v-if="q.status === 'pending' && canWrite">
                    <Button variant="ghost" size="sm" @click="handleApprove(q.id)"><Check class="mr-1 h-3 w-3" />批准</Button>
                    <Button variant="ghost" size="sm" class="text-[hsl(var(--destructive))]" @click="handleReject(q.id)"><X class="mr-1 h-3 w-3" />拒绝</Button>
                  </template>
                  <span v-else class="text-[hsl(var(--muted-foreground))]">{{ q.reject_reason || '—' }}</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>
      </div>
    </div>
  </div>
</template>
