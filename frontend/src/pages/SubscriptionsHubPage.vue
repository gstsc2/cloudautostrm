<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { BarChart3, Flame, Inbox, Plus, Radio, RefreshCw, Rss, Trash2 } from 'lucide-vue-next'

import {
  createDoubanSub,
  createTaskFromMoviePilotSub,
  deleteDoubanSub,
  deleteMoviePilotSub,
  fetchDoubanSubs,
  fetchMoviePilotSubs,
  pullMoviePilotSubs,
  syncDoubanSub,
  type DoubanSub,
  type MoviePilotSub,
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
import PageFrame from '@/components/ui/page-frame/PageFrame.vue'
import SettingsSubRail, { type SettingsSubRailItem } from '@/components/business/settings/SettingsSubRail.vue'
import SubreqSection from '@/components/business/settings/SubreqSection.vue'
import { useToast } from '@/composables/useToast'
import { TASK_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatTime } from '@/lib/monitorOrganize'
import { useAuthStore } from '@/stores/auth'

type TabKey = 'douban' | 'keyword' | 'rss' | 'tmdb' | 'moviepilot' | 'subreq'

const TABS: SettingsSubRailItem[] = [
  { key: 'douban', label: '豆瓣订阅', description: '想看/在看/看过与公开豆列片单', icon: Rss },
  { key: 'keyword', label: '关键词订阅', description: '按关键词匹配网盘资源自动追更', icon: Flame },
  { key: 'rss', label: 'RSS 订阅', description: '站点 RSS 种子/磁力自动拉取', icon: Rss },
  { key: 'tmdb', label: 'TMDB 榜单', description: '热门/高分榜单定时巡检入库', icon: BarChart3 },
  { key: 'moviepilot', label: 'MoviePilot', description: '对接 MP 订阅联动转存', icon: Rss },
  { key: 'subreq', label: '求片与审批', description: '用户求片提交与管理员审批流', icon: Inbox, badge: '协作' },
]

/** 已迁出的旧 Tab 书签自动跳转，保证旧链接零破坏 */
const MOVED_TABS: Record<string, string> = {
  playback: '/dl302?tab=telemetry',
  quality: '/dl302?tab=quality',
  magnet: '/tasks?tab=offline&sub=subs',
  hdhive: '/settings?section=resource_search&sub=hdhive',
}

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

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const { toast } = useToast()

const validTabs = TABS.map((tab) => tab.key)
function resolveTab(val: unknown): TabKey {
  const s = String(val || '') as TabKey
  return validTabs.includes(s) ? s : 'douban'
}
function redirectMovedTab(val: unknown): boolean {
  const target = MOVED_TABS[String(val || '')]
  if (!target) return false
  void router.replace(target)
  return true
}

redirectMovedTab(route.query.tab)
const activeTab = ref<TabKey>(resolveTab(route.query.tab))
const loading = ref(false)
// 求片与审批复用完整版 SubreqSection（自带加载），刷新时通过 key 重新挂载
const subreqRefreshKey = ref(0)

const doubanSubs = ref<DoubanSub[]>([])
const keywordSubs = ref<KeywordSubscriptionItem[]>([])
const rssSubs = ref<RssSubscriptionItem[]>([])
const tmdbSubs = ref<TmdbSubscriptionItem[]>([])
const mpSubs = ref<MoviePilotSub[]>([])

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

const currentDoubanSource = computed(() => DOUBAN_SOURCE_MAP[newDouban.main_category] || DOUBAN_SOURCE_OPTIONS[0])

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

async function loadTab() {
  if (activeTab.value === 'subreq') {
    subreqRefreshKey.value += 1
    return
  }
  loading.value = true
  try {
    if (activeTab.value === 'douban') {
      doubanSubs.value = await fetchDoubanSubs()
    } else if (activeTab.value === 'keyword') {
      keywordSubs.value = await fetchKeywordSubs()
    } else if (activeTab.value === 'rss') {
      rssSubs.value = await fetchRssSubs()
    } else if (activeTab.value === 'tmdb') {
      tmdbSubs.value = await fetchTmdbSubs()
    } else if (activeTab.value === 'moviepilot') {
      mpSubs.value = await fetchMoviePilotSubs()
    }
  } catch (error) {
    toast.error(extractErrorMessage(error, '加载数据失败'))
  } finally {
    loading.value = false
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

function selectTab(tab: TabKey) {
  activeTab.value = tab
  void loadTab()
}

watch(
  () => route.query.tab,
  (val) => {
    if (redirectMovedTab(val)) return
    const t = String(val || '') as TabKey
    if (validTabs.includes(t) && t !== activeTab.value) selectTab(t)
  },
)

onMounted(loadTab)
</script>

<template>
  <div class="min-h-full">
    <PageHeader
      title="自动订阅"
      subtitle="统一管理豆瓣片单/榜单、关键词、RSS、TMDB、MoviePilot 自动追更与求片审批（TG 机器人与群组监控已归入「系统设置 → 通知与交互」）"
      :icon="Rss"
    >
      <template #actions>
        <div class="flex flex-wrap items-center gap-2">
          <Button variant="outline" size="sm" @click="router.push('/settings?section=notifications&channel=telegram')">
            <Radio class="mr-1.5 h-3.5 w-3.5" />
            TG 监控设置
          </Button>
          <Button variant="outline" size="sm" :disabled="loading" @click="loadTab">
            <RefreshCw class="mr-1.5 h-4 w-4" :class="loading ? 'animate-spin' : ''" />
            刷新
          </Button>
        </div>
      </template>
    </PageHeader>

    <div class="px-4 py-6 sm:px-6">
      <div class="mx-auto max-w-7xl">
      <PageFrame>
      <SettingsSubRail
        :items="TABS"
        :model-value="activeTab"
        :top-divider="false"
        aria-label="自动订阅导航"
        @update:model-value="selectTab($event as TabKey)"
      >
      <div class="space-y-4">
      <!-- 豆瓣订阅（支持：用户想看/在看/看过 + 公开豆列片单 + 分类榜单） -->
      <template v-if="activeTab === 'douban'">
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
        <div class="overflow-hidden rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))]">
          <div v-if="loading && !doubanSubs.length" class="space-y-2 p-4">
            <div v-for="i in 3" :key="i" class="h-10 animate-pulse rounded-lg bg-[hsl(var(--muted)/0.65)]" />
          </div>
          <div v-else-if="!doubanSubs.length" class="py-12 px-4 text-center space-y-1.5 text-xs text-[hsl(var(--muted-foreground))]">
            <div class="font-medium text-[hsl(var(--foreground))]">暂无豆瓣订阅</div>
            <p>在上方填写豆瓣用户 ID、公开豆列或热门榜单后点击「添加豆瓣订阅」，系统会按定时计划自动搜片追更。</p>
          </div>
          <template v-else>
            <div class="divide-y divide-[hsl(var(--border))] md:hidden">
              <div v-for="s in doubanSubs" :key="`md-${s.id}`" class="space-y-2 p-3.5 text-xs">
                <div class="flex items-start justify-between gap-2">
                  <div class="font-semibold text-[13.5px] text-[hsl(var(--foreground))]">{{ s.name }}</div>
                  <span class="pill pill--info shrink-0">{{ doubanSourceLabel(s.main_category) }}</span>
                </div>
                <div class="flex flex-wrap items-center gap-x-2.5 gap-y-1 text-[11px] text-[hsl(var(--muted-foreground))]">
                  <span class="font-mono text-[hsl(var(--foreground)/0.85)]">{{ s.sub_category }}</span>
                  <span>Top {{ s.top_n }} · ≥ {{ s.min_rating }}</span>
                  <span>上次：{{ formatTime(s.last_synced_at) }}</span>
                </div>
                <div class="flex items-center justify-end gap-2 pt-0.5">
                  <Button variant="outline" size="sm" class="h-8 px-3 text-xs" @click="handleSyncDouban(s.id)">立即同步</Button>
                  <Button v-if="canWrite" variant="ghost" size="sm" class="h-8 px-2 text-[hsl(var(--destructive))]" @click="handleDeleteDouban(s.id)">
                    <Trash2 class="h-3.5 w-3.5" />
                  </Button>
                </div>
              </div>
            </div>
            <div class="hidden overflow-x-auto md:block">
              <table class="mp-table w-full text-xs">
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
            按周期从已启用的网盘搜索源（CloudSaver / PanSou / TG 频道）自动匹配关键词、画质与网盘类型，并支持一键或自动创建追剧任务。
          </p>
        </div>
        <div class="overflow-hidden rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))]">
          <div v-if="!keywordSubs.length" class="py-12 text-center text-xs text-[hsl(var(--muted-foreground))]">暂无关键词订阅</div>
          <template v-else>
            <div class="divide-y divide-[hsl(var(--border))] md:hidden">
              <div v-for="k in keywordSubs" :key="`mk-${k.id}`" class="space-y-2 p-3.5 text-xs">
                <div class="flex items-start justify-between gap-2">
                  <div class="font-semibold text-[13.5px] text-[hsl(var(--foreground))]">{{ k.name }}</div>
                  <span v-if="k.quality.length" class="pill pill--info shrink-0">{{ k.quality.join('/') }}</span>
                </div>
                <div class="break-words text-xs text-[hsl(var(--foreground)/0.85)]">{{ k.keywords.join('、') }}</div>
                <div class="text-[11px] text-[hsl(var(--muted-foreground))]">
                  <span v-if="k.last_error" class="text-rose-500">{{ k.last_error }}</span>
                  <span v-else>命中 {{ k.last_matches.length }} 条 · {{ formatTime(k.last_run_at) }}</span>
                </div>
                <div class="flex items-center justify-end gap-2 pt-0.5">
                  <Button variant="outline" size="sm" class="h-8 px-3 text-xs" @click="handleSyncKeyword(k.id)">立即搜索</Button>
                  <Button v-if="canWrite" variant="ghost" size="sm" class="h-8 px-2 text-[hsl(var(--destructive))]" @click="handleDeleteKeyword(k.id)">
                    <Trash2 class="h-3.5 w-3.5" />
                  </Button>
                </div>
              </div>
            </div>
            <div class="hidden overflow-x-auto md:block">
              <table class="mp-table w-full text-xs">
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
        <div class="overflow-hidden rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))]">
          <div v-if="!rssSubs.length" class="py-12 text-center text-xs text-[hsl(var(--muted-foreground))]">暂无 RSS 订阅</div>
          <template v-else>
            <div class="divide-y divide-[hsl(var(--border))] md:hidden">
              <div v-for="r in rssSubs" :key="`mr-${r.id}`" class="space-y-2 p-3.5 text-xs">
                <div class="font-semibold text-[13.5px] text-[hsl(var(--foreground))]">{{ r.name }}</div>
                <div class="truncate font-mono text-[11px] text-[hsl(var(--muted-foreground))]">{{ r.feed_url }}</div>
                <div class="text-[11px] text-[hsl(var(--muted-foreground))]">
                  <span v-if="r.last_error" class="text-rose-500">{{ r.last_error }}</span>
                  <span v-else>上次抓取：{{ formatTime(r.last_fetched_at) }}</span>
                </div>
                <div class="flex items-center justify-end gap-2 pt-0.5">
                  <Button variant="outline" size="sm" class="h-8 px-3 text-xs" @click="handleSyncRss(r.id)">立即抓取</Button>
                  <Button v-if="canWrite" variant="ghost" size="sm" class="h-8 px-2 text-[hsl(var(--destructive))]" @click="handleDeleteRss(r.id)">
                    <Trash2 class="h-3.5 w-3.5" />
                  </Button>
                </div>
              </div>
            </div>
            <div class="hidden overflow-x-auto md:block">
              <table class="mp-table w-full text-xs">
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
        </div>
      </template>

      <!-- F-064c: TMDB 榜单 / 片单 / 人物订阅 -->
      <template v-else-if="activeTab === 'tmdb'">
        <div v-if="canWrite" class="space-y-2.5 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3">
          <p class="text-xs text-[hsl(var(--muted-foreground))]">
            按 TMDB 热门高分条件、公开片单（浏览器 URL 中的 List ID）或演员/导演作品集（Person ID）自动同步片目；开启「自动建任务」后命中新片会自动创建追剧并进入自动搜源。
          </p>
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
        <div class="overflow-hidden rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))]">
          <div v-if="!tmdbSubs.length" class="py-12 text-center text-xs text-[hsl(var(--muted-foreground))]">暂无 TMDB 订阅</div>
          <template v-else>
            <div class="divide-y divide-[hsl(var(--border))] md:hidden">
              <div v-for="t in tmdbSubs" :key="`mt-${t.id}`" class="space-y-2 p-3.5 text-xs">
                <div class="flex items-start justify-between gap-2">
                  <div class="font-semibold text-[13.5px] text-[hsl(var(--foreground))]">{{ t.name }}</div>
                  <span class="pill pill--info shrink-0">{{ t.kind }}</span>
                </div>
                <div class="flex flex-wrap items-center gap-x-2.5 gap-y-1 text-[11px] text-[hsl(var(--muted-foreground))]">
                  <span>{{ t.media_type }} · Top {{ t.top_n }} · ≥{{ t.min_vote }}</span>
                  <span v-if="t.last_error" class="text-rose-500">{{ t.last_error }}</span>
                  <span v-else>{{ t.last_items.length }} 部 · {{ formatTime(t.last_synced_at) }}</span>
                </div>
                <div class="flex items-center justify-end gap-2 pt-0.5">
                  <Button variant="outline" size="sm" class="h-8 px-3 text-xs" @click="handleSyncTmdb(t.id)">立即同步</Button>
                  <Button v-if="canWrite" variant="ghost" size="sm" class="h-8 px-2 text-[hsl(var(--destructive))]" @click="handleDeleteTmdb(t.id)">
                    <Trash2 class="h-3.5 w-3.5" />
                  </Button>
                </div>
              </div>
            </div>
            <div class="hidden overflow-x-auto md:block">
              <table class="mp-table w-full text-xs">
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
        </div>
      </template>

      <!-- MoviePilot 订阅 -->
      <template v-else-if="activeTab === 'moviepilot'">
        <div v-if="canWrite" class="space-y-2 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3">
          <p class="text-xs text-[hsl(var(--muted-foreground))]">
            拉取已有 MoviePilot 实例的订阅列表并转为本站网盘追剧任务；API Token 可在 MoviePilot「设定 → 基础 → API_TOKEN」中查看。
          </p>
          <div class="flex flex-wrap items-center gap-2">
            <Input v-model="mpPull.base_url" class="w-64" placeholder="MoviePilot 地址，如 http://192.168.1.10:3000" />
            <Input v-model="mpPull.api_token" type="password" class="w-56" placeholder="API Token" />
            <Button size="sm" @click="handlePullMP">立即拉取订阅</Button>
          </div>
        </div>
        <div class="overflow-hidden rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))]">
          <div v-if="loading && !mpSubs.length" class="space-y-2 p-4">
            <div v-for="i in 3" :key="i" class="h-10 animate-pulse rounded-lg bg-[hsl(var(--muted)/0.65)]" />
          </div>
          <div v-else-if="!mpSubs.length" class="py-12 px-4 text-center space-y-1.5 text-xs text-[hsl(var(--muted-foreground))]">
            <div class="font-medium text-[hsl(var(--foreground))]">暂无 MoviePilot 订阅记录</div>
            <p>在上方填写 MoviePilot 地址与 API Token 后点击「立即拉取订阅」，即可将 MP 订阅同步转为本站网盘追剧任务。</p>
          </div>
          <template v-else>
            <div class="divide-y divide-[hsl(var(--border))] md:hidden">
              <div v-for="m in mpSubs" :key="`mm-${m.id}`" class="space-y-2 p-3.5 text-xs">
                <div class="flex items-start justify-between gap-2">
                  <div class="font-semibold text-[13.5px] text-[hsl(var(--foreground))]">{{ m.title }}</div>
                  <span class="pill pill--info shrink-0">{{ m.state }}</span>
                </div>
                <div class="flex flex-wrap items-center gap-x-2.5 gap-y-1 text-[11px] text-[hsl(var(--muted-foreground))]">
                  <span>{{ m.media_type }} {{ m.season != null ? `S${m.season}` : '' }}</span>
                  <span>TMDB: {{ m.tmdb_id ?? '—' }}</span>
                  <span v-if="m.linked_task_id">任务 #{{ m.linked_task_id }}</span>
                </div>
                <div class="flex items-center justify-end gap-2 pt-0.5">
                  <Button v-if="canWrite && !m.linked_task_id" variant="outline" size="sm" class="h-8 px-3 text-xs" @click="handleCreateTaskFromMP(m.id)">转追剧任务</Button>
                  <Button v-if="canWrite" variant="ghost" size="sm" class="h-8 px-2 text-[hsl(var(--destructive))]" @click="handleDeleteMP(m.id)">
                    <Trash2 class="h-3.5 w-3.5" />
                  </Button>
                </div>
              </div>
            </div>
            <div class="hidden overflow-x-auto md:block">
              <table class="mp-table w-full text-xs">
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
        </div>
      </template>

      <!-- 求片通道与审批 -->
      <template v-else-if="activeTab === 'subreq'">
        <!-- 复用完整版求片组件（总开关 / 入站通道 / 审批队列），原设置页「订阅请求」已并入此处 -->
        <SubreqSection :key="`subreq-${subreqRefreshKey}`" />
      </template>
      </div>
      </SettingsSubRail>
      </PageFrame>
      </div>
    </div>
  </div>
</template>
