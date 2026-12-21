<script setup lang="ts">
import { computed, nextTick, onMounted, reactive, ref, watch } from 'vue'
import { onBeforeRouteLeave, useRoute, useRouter } from 'vue-router'
import {
  ChevronDown,
  Eye,
  Inbox,
  Loader2,
  Magnet,
  Pencil,
  Play,
  Plus,
  Radio,
  RefreshCw,
  Rss,
  Search,
  Trash2,
} from 'lucide-vue-next'

import {
  createTaskFromMoviePilotSub,
  deleteDoubanSub,
  deleteMoviePilotSub,
  fetchDoubanSubs,
  fetchMoviePilotSubs,
  fetchSubreqRequests,
  syncDoubanSub,
  updateDoubanSub,
  type DoubanSub,
  type MoviePilotSub,
} from '@/api/extensionsHub'
import {
  deleteKeywordSub,
  deleteRssSub,
  deleteTmdbSub,
  fetchKeywordSubs,
  fetchRssSubs,
  fetchTmdbSubs,
  syncKeywordSub,
  syncRssSub,
  syncTmdbSub,
  updateKeywordSub,
  updateRssSub,
  updateTmdbSub,
  type KeywordSubscriptionItem,
  type RssSubscriptionItem,
  type TmdbSubscriptionItem,
} from '@/api/opsCenter'
import {
  deleteMagnetSubscription,
  fetchMagnetSubscriptions,
  runMagnetSubscription,
  updateMagnetSubscription,
  type MagnetSubscriptionItem,
} from '@/api/magnetTelegram'
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import PageFrame from '@/components/ui/page-frame/PageFrame.vue'
import PageHeader from '@/components/ui/page-header/PageHeader.vue'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import SubreqSection from '@/components/business/settings/SubreqSection.vue'
import CreateSubscriptionModal, {
  type SubscriptionSourceType,
} from '@/components/business/subscriptions/CreateSubscriptionModal.vue'
import EditSubscriptionModal, {
  type EditableSubPayload,
} from '@/components/business/subscriptions/EditSubscriptionModal.vue'
import SubscriptionItemsPreviewModal, {
  type PreviewSubTarget,
} from '@/components/business/subscriptions/SubscriptionItemsPreviewModal.vue'
import MagnetSourcesModal from '@/components/business/subscriptions/MagnetSourcesModal.vue'
import { useToast } from '@/composables/useToast'
import { useSettingsDirtyGuard } from '@/composables/useSettingsDirtyGuard'
import { SUBREQ_READ, TASK_RUN, TASK_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatTime } from '@/lib/monitorOrganize'
import { useAuthStore } from '@/stores/auth'

type SourceFilter = 'all' | SubscriptionSourceType

interface UnifiedSubRow {
  uid: string
  source: SubscriptionSourceType
  id: number | string
  name: string
  badgeLabel: string
  badgeCls: string
  summary: string
  metaText: string
  statusText: string
  errorText: string
  autoCreate: boolean | null
  enabled: boolean | null
  linkedTaskId: number | null
  rawDouban?: DoubanSub
  rawKeyword?: KeywordSubscriptionItem
  rawRss?: RssSubscriptionItem
  rawTmdb?: TmdbSubscriptionItem
  rawMagnet?: MagnetSubscriptionItem
}

const DOUBAN_LABELS: Record<string, string> = {
  user_wish: '豆瓣想看',
  user_do: '豆瓣在看',
  user_collect: '豆瓣看过',
  doulist: '豆瓣豆列',
  movie_hot: '热门电影榜',
  tv_hot: '热门剧集榜',
  tv_variety_show: '热门综艺榜',
  movie_top250: '电影 Top250',
}

const SOURCE_META: Record<SubscriptionSourceType, { label: string; badgeCls: string }> = {
  douban: { label: '豆瓣', badgeCls: 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300' },
  keyword: { label: '关键词', badgeCls: 'bg-amber-500/15 text-amber-700 dark:text-amber-300' },
  rss: { label: 'RSS 片单', badgeCls: 'bg-sky-500/15 text-sky-700 dark:text-sky-300' },
  tmdb: { label: 'TMDB', badgeCls: 'bg-indigo-500/15 text-indigo-700 dark:text-indigo-300' },
  magnet: { label: '115 磁力', badgeCls: 'bg-rose-500/15 text-rose-700 dark:text-rose-300' },
  moviepilot: { label: 'MoviePilot', badgeCls: 'bg-violet-500/15 text-violet-700 dark:text-violet-300' },
}

const VALID_SOURCES: SubscriptionSourceType[] = ['douban', 'keyword', 'rss', 'tmdb', 'magnet', 'moviepilot']

/** 已迁出的旧 Tab 书签自动跳转，保证旧链接零破坏 */
const MOVED_TABS: Record<string, string> = {
  playback: '/logs?tab=playback',
  quality: '/logs?tab=playback&sub=quality',
  hdhive: '/settings?section=engines&sub=search',
}

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const canRun = computed(() => auth.permissions.includes(TASK_RUN))
const canReadSubreq = computed(() => auth.permissions.includes(SUBREQ_READ))
const { toast } = useToast()

function redirectMovedTab(val: unknown): boolean {
  const target = MOVED_TABS[String(val || '')]
  if (!target) return false
  void router.replace(target)
  return true
}

function resolveInitialSource(): SourceFilter {
  const s = String(route.query.source || route.query.tab || '') as SubscriptionSourceType
  return VALID_SOURCES.includes(s) ? s : 'all'
}

const sourceFilter = ref<SourceFilter>(resolveInitialSource())
const searchQuery = ref('')
const loading = ref(false)
const busyActionKey = ref<string | null>(null)

const createModalOpen = ref(false)
const magnetSourcesModalOpen = ref(false)
const editTarget = ref<EditableSubPayload | null>(null)
const editModalOpen = ref(false)
const previewTarget = ref<PreviewSubTarget | null>(null)
const previewModalOpen = ref(false)

const subreqExpanded = ref(String(route.query.tab || '') === 'subreq')
const subreqSectionEl = ref<HTMLElement | null>(null)
const subreqPendingCount = ref(0)
const subreqSection = ref<InstanceType<typeof SubreqSection> | null>(null)
const subreqOpened = ref(subreqExpanded.value)
watch(subreqExpanded, expanded => {
  if (expanded) subreqOpened.value = true
})
const { confirmLeaveIfDirty } = useSettingsDirtyGuard()
onBeforeRouteLeave(() => confirmLeaveIfDirty('离开后，未保存的通道设置和未提交的求片内容将丢失。确定离开吗？'))

const doubanSubs = ref<DoubanSub[]>([])
const keywordSubs = ref<KeywordSubscriptionItem[]>([])
const rssSubs = ref<RssSubscriptionItem[]>([])
const tmdbSubs = ref<TmdbSubscriptionItem[]>([])
const magnetSubs = ref<MagnetSubscriptionItem[]>([])
const mpSubs = ref<MoviePilotSub[]>([])

const deleteTarget = reactive<{ open: boolean; row: UnifiedSubRow | null; busy: boolean }>({
  open: false,
  row: null,
  busy: false,
})

function scrollToSubreq() {
  void nextTick(() => {
    subreqSectionEl.value?.scrollIntoView({ behavior: 'smooth', block: 'start' })
  })
}

async function peekSubreqPending() {
  if (!canReadSubreq.value) return
  try {
    const res = await fetchSubreqRequests('pending', undefined, 1, 1)
    subreqPendingCount.value = Number(res.total || 0)
    if (subreqPendingCount.value > 0) {
      subreqExpanded.value = true
    }
  } catch {
    // 非阻断
  }
}

async function loadAllSubscriptions() {
  loading.value = true
  try {
    const [dRes, kRes, rRes, tRes, mRes, mpRes] = await Promise.allSettled([
      fetchDoubanSubs(),
      fetchKeywordSubs(),
      fetchRssSubs(),
      fetchTmdbSubs(),
      fetchMagnetSubscriptions(),
      fetchMoviePilotSubs(),
    ])
    if (dRes.status === 'fulfilled') doubanSubs.value = dRes.value || []
    if (kRes.status === 'fulfilled') keywordSubs.value = kRes.value || []
    if (rRes.status === 'fulfilled') rssSubs.value = rRes.value || []
    if (tRes.status === 'fulfilled') tmdbSubs.value = tRes.value || []
    if (mRes.status === 'fulfilled') magnetSubs.value = mRes.value || []
    if (mpRes.status === 'fulfilled') mpSubs.value = mpRes.value || []

    const failedCount = [dRes, kRes, rRes, tRes, mRes, mpRes].filter((x) => x.status === 'rejected').length
    if (failedCount === 6) {
      toast.error('加载自动订阅列表失败')
    }
    return failedCount
  } finally {
    loading.value = false
  }
}

async function handleRefreshAll() {
  const [failed] = await Promise.all([loadAllSubscriptions(), peekSubreqPending(), subreqSection.value?.refresh()])
  if (!failed) toast.success('已刷新')
  else if (failed < 6) toast.info('部分订阅未能刷新，请稍后重试')
}

const allRows = computed<UnifiedSubRow[]>(() => {
  const rows: UnifiedSubRow[] = []

  for (const s of doubanSubs.value) {
    const catLabel = DOUBAN_LABELS[s.main_category] || s.main_category
    rows.push({
      uid: `douban:${s.id}`,
      source: 'douban',
      id: s.id,
      name: s.name,
      badgeLabel: SOURCE_META.douban.label,
      badgeCls: SOURCE_META.douban.badgeCls,
      summary: `${catLabel} · ${s.sub_category}`,
      metaText: `Top ${s.top_n}${s.min_rating > 0 ? ` · ≥ ${s.min_rating} 分` : ''}`,
      statusText: s.last_synced_at ? `上次同步 ${formatTime(s.last_synced_at)}` : '尚未同步',
      errorText: '',
      autoCreate: Boolean(s.auto_create_task),
      enabled: Boolean(s.enabled),
      linkedTaskId: null,
      rawDouban: s,
    })
  }

  for (const k of keywordSubs.value) {
    rows.push({
      uid: `keyword:${k.id}`,
      source: 'keyword',
      id: k.id,
      name: k.name,
      badgeLabel: SOURCE_META.keyword.label,
      badgeCls: SOURCE_META.keyword.badgeCls,
      summary: k.keywords.join('、'),
      metaText: k.quality.length ? `画质偏好：${k.quality.join(' / ')}` : '全画质匹配',
      statusText: `上次命中 ${k.last_matches.length} 条 · ${formatTime(k.last_run_at)}`,
      errorText: k.last_error || '',
      autoCreate: Boolean(k.auto_create_task),
      enabled: Boolean(k.enabled),
      linkedTaskId: null,
      rawKeyword: k,
    })
  }

  for (const r of rssSubs.value) {
    rows.push({
      uid: `rss:${r.id}`,
      source: 'rss',
      id: r.id,
      name: r.name,
      badgeLabel: SOURCE_META.rss.label,
      badgeCls: SOURCE_META.rss.badgeCls,
      summary: r.feed_url,
      metaText: r.include_regex ? `包含正则：${r.include_regex}` : '仅提片名联动网盘搜源',
      statusText: r.last_fetched_at ? `上次抓取 ${formatTime(r.last_fetched_at)}` : '尚未抓取',
      errorText: r.last_error || '',
      autoCreate: Boolean(r.auto_create_task),
      enabled: Boolean(r.enabled),
      linkedTaskId: null,
      rawRss: r,
    })
  }

  for (const t of tmdbSubs.value) {
    const kindMap: Record<string, string> = { discover: '条件发现', list: '公开片单', person: '人物作品集' }
    rows.push({
      uid: `tmdb:${t.id}`,
      source: 'tmdb',
      id: t.id,
      name: t.name,
      badgeLabel: SOURCE_META.tmdb.label,
      badgeCls: SOURCE_META.tmdb.badgeCls,
      summary: `${kindMap[t.kind] || t.kind} · ${t.media_type === 'tv' ? '剧集' : t.media_type === 'movie' ? '电影' : '全部'}`,
      metaText: `Top ${t.top_n} · ≥ ${t.min_vote} 分`,
      statusText: `${t.last_items.length} 部 · ${formatTime(t.last_synced_at)}`,
      errorText: t.last_error || '',
      autoCreate: Boolean(t.auto_create_task),
      enabled: Boolean(t.enabled),
      linkedTaskId: null,
      rawTmdb: t,
    })
  }

  for (const mg of magnetSubs.value) {
    const ruleParts: string[] = [`关键词：${mg.keyword}`]
    if (mg.include_regex) ruleParts.push(`+ ${mg.include_regex}`)
    if (mg.exclude_regex) ruleParts.push(`- ${mg.exclude_regex}`)
    if (mg.min_size_mb > 0 || mg.max_size_mb > 0) ruleParts.push(`${mg.min_size_mb}~${mg.max_size_mb || '∞'} MB`)
    rows.push({
      uid: `magnet:${mg.id}`,
      source: 'magnet',
      id: mg.id,
      name: mg.name,
      badgeLabel: SOURCE_META.magnet.label,
      badgeCls: SOURCE_META.magnet.badgeCls,
      summary: ruleParts.join(' · '),
      metaText: `115 目录：${mg.savepath} · 累计提交 ${mg.submitted_count} 条`,
      statusText: mg.last_run_at ? `上次巡检 ${formatTime(mg.last_run_at)}` : '尚未巡检',
      errorText: mg.last_error || '',
      autoCreate: null,
      enabled: Boolean(mg.enabled),
      linkedTaskId: null,
      rawMagnet: mg,
    })
  }

  for (const m of mpSubs.value) {
    rows.push({
      uid: `moviepilot:${m.id}`,
      source: 'moviepilot',
      id: m.id,
      name: m.title,
      badgeLabel: SOURCE_META.moviepilot.label,
      badgeCls: SOURCE_META.moviepilot.badgeCls,
      summary: `${m.media_type}${m.season != null ? ` S${m.season}` : ''} · TMDB ${m.tmdb_id ?? '—'}`,
      metaText: m.linked_task_id ? `已关联追剧任务 #${m.linked_task_id}` : '待转为本站追剧任务',
      statusText: `MP 状态：${m.state}`,
      errorText: '',
      autoCreate: null,
      enabled: null,
      linkedTaskId: m.linked_task_id ?? null,
    })
  }

  return rows
})

const sourceCounts = computed<Record<SourceFilter, number>>(() => ({
  all: allRows.value.length,
  douban: doubanSubs.value.length,
  keyword: keywordSubs.value.length,
  rss: rssSubs.value.length,
  tmdb: tmdbSubs.value.length,
  magnet: magnetSubs.value.length,
  moviepilot: mpSubs.value.length,
}))

const FILTER_PILLS: Array<{ key: SourceFilter; label: string }> = [
  { key: 'all', label: '全部' },
  { key: 'douban', label: '豆瓣' },
  { key: 'keyword', label: '关键词' },
  { key: 'rss', label: 'RSS 片单' },
  { key: 'tmdb', label: 'TMDB' },
  { key: 'magnet', label: '115 磁力' },
  { key: 'moviepilot', label: 'MoviePilot' },
]

const filteredRows = computed(() => {
  const q = searchQuery.value.trim().toLowerCase()
  return allRows.value.filter((row) => {
    if (sourceFilter.value !== 'all' && row.source !== sourceFilter.value) return false
    if (!q) return true
    return (
      row.name.toLowerCase().includes(q)
      || row.summary.toLowerCase().includes(q)
      || row.metaText.toLowerCase().includes(q)
      || row.badgeLabel.toLowerCase().includes(q)
    )
  })
})

async function handleRunRow(row: UnifiedSubRow, dryRun = false) {
  const actionKey = `${row.uid}:${dryRun ? 'dry' : 'run'}`
  busyActionKey.value = actionKey
  try {
    if (row.source === 'douban') {
      const res = await syncDoubanSub(Number(row.id))
      if (res.ok) toast.success(res.message)
      else toast.error(res.message)
    } else if (row.source === 'keyword') {
      const res = await syncKeywordSub(Number(row.id))
      const { matched = 0, created_tasks: created = 0, failed_sources: failed = 0 } = res
      const error = res.error?.trim()
      const summary = `已匹配 ${matched} 条，新建任务 ${created} 个`
      if (res.ok === false || (error && !matched)) {
        const reason = error && /^[\p{Script=Han}\d ，。、：“”「」（）]{1,80}$/u.test(error) ? error : ''
        toast.error(reason ? `搜索失败：${reason}，请稍后重试` : '搜索超时或网盘/搜索源异常，请稍后重试')
      } else if (res.partial || failed > 0 || res.warning || error) {
        const sources = failed > 0 ? `${failed} 个搜索源` : '部分搜索源'
        toast.info(`${summary}。${sources}未能完成搜索，请稍后重试`)
      } else {
        toast.success(`搜索完成：${summary}`)
      }
    } else if (row.source === 'rss') {
      const res = await syncRssSub(Number(row.id))
      toast.success(res.message || `已抓取 ${res.fetched ?? 0} 条，新增 ${res.new_entries ?? 0} 条`)
    } else if (row.source === 'tmdb') {
      const res = await syncTmdbSub(Number(row.id))
      toast.success(res.message || `已同步 ${res.fetched ?? 0} 部，建任务 ${res.created_tasks ?? 0} 个`)
    } else if (row.source === 'magnet') {
      const res = await runMagnetSubscription(String(row.id), dryRun)
      toast.success(
        dryRun
          ? `预演完成：候选 ${res.total_candidates} 条，匹配 ${res.matched_count} 条`
          : `执行完成：匹配 ${res.matched_count} 条，提交 115 离线 ${res.submitted_count} 条`,
      )
    } else if (row.source === 'moviepilot') {
      const res = await createTaskFromMoviePilotSub(Number(row.id))
      if (res.ok) toast.success(res.message)
      else toast.error(res.message)
    }
    if (!dryRun) await loadAllSubscriptions()
  } catch (e) {
    toast.error(row.source === 'keyword' ? '搜索失败，请稍后重试' : extractErrorMessage(e, '执行失败'))
  } finally {
    busyActionKey.value = null
  }
}

async function handleToggleMagnetEnabled(row: UnifiedSubRow, nextEnabled: boolean) {
  if (!row.rawMagnet) return
  try {
    await updateMagnetSubscription(String(row.id), { enabled: nextEnabled })
    row.rawMagnet.enabled = nextEnabled
    toast.success(nextEnabled ? `已启用「${row.name}」` : `已暂停「${row.name}」`)
  } catch (e) {
    toast.error(extractErrorMessage(e, '更新状态失败'))
  }
}

async function handleToggleAutoCreate(row: UnifiedSubRow, nextVal: boolean) {
  if (!canWrite.value) return
  try {
    if (row.source === 'douban' && row.rawDouban) {
      await updateDoubanSub(row.rawDouban.id, { auto_create_task: nextVal })
      row.rawDouban.auto_create_task = nextVal
    } else if (row.source === 'keyword' && row.rawKeyword) {
      await updateKeywordSub(row.rawKeyword.id, { auto_create_task: nextVal })
      row.rawKeyword.auto_create_task = nextVal
    } else if (row.source === 'rss' && row.rawRss) {
      await updateRssSub(row.rawRss.id, { auto_create_task: nextVal })
      row.rawRss.auto_create_task = nextVal
    } else if (row.source === 'tmdb' && row.rawTmdb) {
      await updateTmdbSub(row.rawTmdb.id, { auto_create_task: nextVal })
      row.rawTmdb.auto_create_task = nextVal
    } else {
      return
    }
    toast.success(nextVal ? `已开启「${row.name}」自动建任务` : `已关闭「${row.name}」自动建任务`)
  } catch (e) {
    toast.error(extractErrorMessage(e, '更新自动建任务开关失败'))
  }
}

function openEditModal(row: UnifiedSubRow) {
  if (row.source === 'douban' && row.rawDouban) {
    editTarget.value = { source: 'douban', item: row.rawDouban }
  } else if (row.source === 'keyword' && row.rawKeyword) {
    editTarget.value = { source: 'keyword', item: row.rawKeyword }
  } else if (row.source === 'rss' && row.rawRss) {
    editTarget.value = { source: 'rss', item: row.rawRss }
  } else if (row.source === 'tmdb' && row.rawTmdb) {
    editTarget.value = { source: 'tmdb', item: row.rawTmdb }
  } else if (row.source === 'magnet' && row.rawMagnet) {
    editTarget.value = { source: 'magnet', item: row.rawMagnet }
  } else {
    return
  }
  editModalOpen.value = true
}

function openPreviewModal(row: UnifiedSubRow) {
  if (row.source === 'douban' && row.rawDouban) {
    previewTarget.value = { source: 'douban', item: row.rawDouban }
  } else if (row.source === 'keyword' && row.rawKeyword) {
    previewTarget.value = { source: 'keyword', item: row.rawKeyword }
  } else if (row.source === 'rss' && row.rawRss) {
    previewTarget.value = { source: 'rss', item: row.rawRss }
  } else if (row.source === 'tmdb' && row.rawTmdb) {
    previewTarget.value = { source: 'tmdb', item: row.rawTmdb }
  } else {
    return
  }
  previewModalOpen.value = true
}

function askDeleteRow(row: UnifiedSubRow) {
  deleteTarget.row = row
  deleteTarget.open = true
}

async function confirmDeleteRow() {
  const row = deleteTarget.row
  if (!row || deleteTarget.busy) return
  deleteTarget.busy = true
  try {
    if (row.source === 'douban') await deleteDoubanSub(Number(row.id))
    else if (row.source === 'keyword') await deleteKeywordSub(Number(row.id))
    else if (row.source === 'rss') await deleteRssSub(Number(row.id))
    else if (row.source === 'tmdb') await deleteTmdbSub(Number(row.id))
    else if (row.source === 'magnet') await deleteMagnetSubscription(String(row.id))
    else if (row.source === 'moviepilot') await deleteMoviePilotSub(Number(row.id))
    toast.success(`已删除「${row.name}」`)
    deleteTarget.open = false
    deleteTarget.row = null
    await loadAllSubscriptions()
  } catch (e) {
    toast.error(extractErrorMessage(e, '删除失败'))
  } finally {
    deleteTarget.busy = false
  }
}

function handleSubscriptionCreated(src: SubscriptionSourceType) {
  if (sourceFilter.value !== 'all' && sourceFilter.value !== src) {
    sourceFilter.value = src
  }
  void loadAllSubscriptions()
}

watch(
  () => [route.query.tab, route.query.source],
  ([tab, source]) => {
    if (redirectMovedTab(tab)) return
    if (String(tab || '') === 'subreq') {
      subreqExpanded.value = true
      scrollToSubreq()
      return
    }
    const candidate = String(source || tab || '') as SubscriptionSourceType
    if (VALID_SOURCES.includes(candidate)) {
      sourceFilter.value = candidate
    }
  },
)

onMounted(() => {
  if (redirectMovedTab(route.query.tab)) return
  void loadAllSubscriptions()
  if (canReadSubreq.value) {
    void peekSubreqPending()
    if (String(route.query.tab || '') === 'subreq') {
      scrollToSubreq()
    }
  }
})
</script>

<template>
  <div class="min-h-full">
    <PageHeader
      title="自动订阅"
      subtitle="统一管理豆瓣、关键词、RSS 片单、TMDB、115 磁力、MoviePilot 自动追更与协作求片审批"
      :icon="Rss"
    >
      <template #actions>
        <div class="flex flex-wrap items-center gap-2">
          <Button v-if="canWrite" size="sm" @click="createModalOpen = true">
            <Plus class="mr-1.5 h-4 w-4" />
            新建订阅
          </Button>
          <Button variant="outline" size="sm" @click="magnetSourcesModalOpen = true">
            <Magnet class="mr-1.5 h-3.5 w-3.5" />
            磁力搜索源
          </Button>
          <Button variant="outline" size="sm" @click="router.push('/settings?section=notifications&channel=telegram')">
            <Radio class="mr-1.5 h-3.5 w-3.5" />
            TG 监控设置
          </Button>
          <Button variant="outline" size="sm" :disabled="loading" @click="handleRefreshAll">
            <RefreshCw class="mr-1.5 h-4 w-4" :class="loading ? 'animate-spin' : ''" />
            刷新
          </Button>
        </div>
      </template>
    </PageHeader>

    <div class="px-4 py-6 sm:px-6">
      <div class="mx-auto max-w-7xl">
        <PageFrame>
          <div class="space-y-4">
            <!-- 1. 顶部可折叠：求片与审批（置顶不随订阅规则增多而被顶到底部；有待审批或 ?tab=subreq 自动展开） -->
            <div v-if="canReadSubreq" ref="subreqSectionEl" id="subreq-section" class="glass-panel overflow-hidden">
              <div
                class="flex flex-wrap items-center justify-between gap-2 px-4 py-3 cursor-pointer select-none transition hover:bg-[hsl(var(--muted)/0.25)]"
                @click="subreqExpanded = !subreqExpanded"
              >
                <div class="flex min-w-0 items-center gap-2.5">
                  <span class="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-[hsl(var(--primary)/0.12)] text-[hsl(var(--primary))]">
                    <Inbox class="h-4 w-4" />
                  </span>
                  <div class="min-w-0">
                    <div class="flex flex-wrap items-center gap-2">
                      <span class="text-sm font-semibold text-[hsl(var(--foreground))]">求片与审批</span>
                      <span class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10px] font-medium text-[hsl(var(--muted-foreground))]">
                        协作
                      </span>
                      <span
                        v-if="subreqPendingCount > 0"
                        class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[10.5px] font-semibold text-amber-700 dark:text-amber-300"
                      >
                        {{ subreqPendingCount }} 条待审批
                      </span>
                      <span v-else class="text-[11px] text-[hsl(var(--muted-foreground))]">
                        支持网页 / Telegram / Emby / Webhook 入站求片与管理员审批
                      </span>
                    </div>
                  </div>
                </div>

                <button
                  type="button"
                  class="flex h-7 w-7 items-center justify-center rounded-full text-[hsl(var(--muted-foreground))] transition hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                  :aria-expanded="subreqExpanded"
                  :title="subreqExpanded ? '收起求片与审批' : '展开求片与审批'"
                  @click.stop="subreqExpanded = !subreqExpanded"
                >
                  <ChevronDown class="h-4 w-4 transition-transform duration-200" :class="subreqExpanded ? 'rotate-180' : ''" />
                </button>
              </div>

              <div v-if="subreqOpened" v-show="subreqExpanded" class="border-t border-[hsl(var(--border)/0.65)] p-4">
                <SubreqSection ref="subreqSection" />
              </div>
            </div>

            <!-- 2. 统一自动订阅源工作区（6 类源合表 + 胶囊筛选 + 搜索 + 弹窗新建） -->
            <div class="glass-panel overflow-hidden">
              <div class="flex flex-wrap items-center justify-between gap-3 border-b border-[hsl(var(--border)/0.65)] px-4 py-3">
                <div class="flex flex-wrap items-center gap-1.5">
                  <button
                    v-for="pill in FILTER_PILLS"
                    :key="pill.key"
                    type="button"
                    class="filter-pill"
                    :class="{ 'filter-pill--active': sourceFilter === pill.key }"
                    @click="sourceFilter = pill.key"
                  >
                    <span>{{ pill.label }}</span>
                    <span class="filter-pill__count">{{ sourceCounts[pill.key] }}</span>
                  </button>
                </div>

                <div class="relative w-full sm:w-56">
                  <Search class="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[hsl(var(--muted-foreground))]" />
                  <Input
                    v-model="searchQuery"
                    placeholder="搜索订阅名称 / 规则..."
                    class="h-8 rounded-full border-[hsl(var(--border))] bg-[hsl(var(--background))] pl-8 text-xs"
                  />
                </div>
              </div>

              <div v-if="loading && !allRows.length" class="space-y-2 p-4">
                <div v-for="i in 3" :key="i" class="h-11 animate-pulse rounded-xl bg-[hsl(var(--muted)/0.6)]" />
              </div>

              <div
                v-else-if="!filteredRows.length"
                class="flex flex-col items-center justify-center gap-2.5 px-6 py-14 text-center"
              >
                <div class="flex h-12 w-12 items-center justify-center rounded-full bg-[hsl(var(--muted)/0.7)]">
                  <Rss class="h-6 w-6 text-[hsl(var(--muted-foreground))]" />
                </div>
                <div class="text-sm font-medium text-[hsl(var(--foreground))]">
                  {{ allRows.length ? '当前筛选条件下没有匹配的订阅' : '还没有配置任何自动订阅源' }}
                </div>
                <p class="max-w-md text-xs text-[hsl(var(--muted-foreground))]">
                  {{
                    allRows.length
                      ? '可切换上方来源胶囊或清空搜索关键词查看全部规则。'
                      : '支持豆瓣想看/豆列、关键词搜源、RSS 片单、TMDB 榜单、115 磁力自动订阅与 MoviePilot 拉取，点击下方按钮一步添加。'
                  }}
                </p>
                <div class="mt-1 flex flex-wrap items-center gap-2">
                  <Button
                    v-if="allRows.length && (sourceFilter !== 'all' || searchQuery)"
                    size="sm"
                    variant="outline"
                    class="rounded-full"
                    @click="sourceFilter = 'all'; searchQuery = ''"
                  >
                    查看全部 ({{ allRows.length }})
                  </Button>
                  <Button v-if="canWrite" size="sm" class="rounded-full" @click="createModalOpen = true">
                    <Plus class="mr-1 h-4 w-4" />
                    新建订阅
                  </Button>
                </div>
              </div>

              <template v-else>
                <!-- 移动端卡片流 -->
                <div class="divide-y divide-[hsl(var(--border)/0.7)] md:hidden">
                  <div v-for="row in filteredRows" :key="`m-${row.uid}`" class="space-y-2 p-3.5 text-xs">
                    <div class="flex items-start justify-between gap-2">
                      <div class="min-w-0">
                        <div class="flex flex-wrap items-center gap-1.5">
                          <span class="rounded-full px-2 py-0.5 text-[10px] font-semibold" :class="row.badgeCls">
                            {{ row.badgeLabel }}
                          </span>
                          <span class="truncate text-[13.5px] font-semibold text-[hsl(var(--foreground))]">
                            {{ row.name }}
                          </span>
                        </div>
                        <p class="mt-1 break-all text-xs text-[hsl(var(--foreground)/0.85)]">{{ row.summary }}</p>
                      </div>
                      <ToggleSwitch
                        v-if="row.source === 'magnet' && row.enabled !== null"
                        :model-value="row.enabled"
                        :disabled="!canWrite"
                        @update:model-value="(v: boolean) => handleToggleMagnetEnabled(row, v)"
                      />
                    </div>
                    <div class="flex flex-wrap items-center gap-x-2.5 gap-y-1 text-[11px] text-[hsl(var(--muted-foreground))]">
                      <span>{{ row.metaText }}</span>
                      <label v-if="row.autoCreate !== null" class="inline-flex items-center gap-1.5 cursor-pointer">
                        <ToggleSwitch
                          :model-value="row.autoCreate"
                          :disabled="!canWrite"
                          @update:model-value="(v: boolean) => handleToggleAutoCreate(row, v)"
                        />
                        <span class="text-[10.5px]">自动建任务</span>
                      </label>
                      <span v-if="row.errorText" class="text-rose-500">{{ row.errorText }}</span>
                      <button
                        v-else-if="row.source === 'douban' || row.source === 'keyword' || row.source === 'rss' || row.source === 'tmdb'"
                        type="button"
                        class="underline decoration-dotted underline-offset-2 hover:text-[hsl(var(--primary))] cursor-pointer"
                        @click="openPreviewModal(row)"
                      >
                        {{ row.statusText }}
                      </button>
                      <span v-else>{{ row.statusText }}</span>
                    </div>
                    <div class="flex flex-wrap items-center justify-end gap-1.5 pt-1">
                      <Button
                        v-if="row.source === 'douban' || row.source === 'keyword' || row.source === 'rss' || row.source === 'tmdb'"
                        size="sm"
                        variant="ghost"
                        class="h-7 px-2 text-xs"
                        @click="openPreviewModal(row)"
                      >
                        <Eye class="mr-1 h-3 w-3" />已匹配
                      </Button>
                      <Button
                        v-if="canWrite && row.source !== 'moviepilot'"
                        size="sm"
                        variant="ghost"
                        class="h-7 px-2 text-xs"
                        @click="openEditModal(row)"
                      >
                        <Pencil class="mr-1 h-3 w-3" />编辑
                      </Button>
                      <template v-if="row.source === 'magnet'">
                        <Button size="sm" variant="outline" class="h-7 px-2.5 text-xs" :disabled="!canWrite || busyActionKey === `${row.uid}:dry`" @click="handleRunRow(row, true)">
                          预演
                        </Button>
                        <Button size="sm" class="h-7 px-2.5 text-xs" :disabled="!canWrite || busyActionKey === `${row.uid}:run`" @click="handleRunRow(row, false)">
                          <Play class="mr-1 h-3 w-3" />执行
                        </Button>
                      </template>
                      <template v-else-if="row.source === 'moviepilot'">
                        <Button
                          v-if="canWrite && !row.linkedTaskId"
                          size="sm"
                          variant="outline"
                          class="h-7 px-2.5 text-xs"
                          :disabled="busyActionKey === `${row.uid}:run`"
                          @click="handleRunRow(row)"
                        >
                          转追剧任务
                        </Button>
                      </template>
                      <template v-else>
                        <Button
                          size="sm"
                          variant="outline"
                          class="h-7 px-2.5 text-xs"
                          :disabled="(row.source === 'douban' ? !canRun : !canWrite) || busyActionKey === `${row.uid}:run`"
                          @click="handleRunRow(row)"
                        >
                          <Loader2 v-if="busyActionKey === `${row.uid}:run`" class="mr-1 h-3 w-3 animate-spin" />
                          {{ row.source === 'keyword' ? '立即搜索' : row.source === 'rss' ? '立即抓取' : '立即同步' }}
                        </Button>
                      </template>
                      <Button v-if="canWrite" size="sm" variant="ghost" class="h-7 px-2 text-[hsl(var(--destructive))]" @click="askDeleteRow(row)">
                        <Trash2 class="h-3.5 w-3.5" />
                      </Button>
                    </div>
                  </div>
                </div>

                <!-- 桌面端统一表格 -->
                <div class="hidden overflow-x-auto md:block">
                  <table class="w-full text-left text-xs">
                    <thead class="border-b border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.45)] text-[11px] text-[hsl(var(--muted-foreground))]">
                      <tr>
                        <th class="px-4 py-2.5 font-medium">来源</th>
                        <th class="px-3 py-2.5 font-medium">名称与规则</th>
                        <th class="px-3 py-2.5 font-medium">最近同步 / 状态</th>
                        <th class="px-4 py-2.5 font-medium text-right">操作</th>
                      </tr>
                    </thead>
                    <tbody class="divide-y divide-[hsl(var(--border)/0.65)]">
                      <tr v-for="row in filteredRows" :key="row.uid" class="hover:bg-[hsl(var(--muted)/0.22)]">
                        <td class="whitespace-nowrap px-4 py-3 align-top">
                          <span class="inline-flex items-center rounded-full px-2.5 py-0.5 text-[10.5px] font-semibold" :class="row.badgeCls">
                            {{ row.badgeLabel }}
                          </span>
                        </td>
                        <td class="max-w-md px-3 py-3 align-top">
                          <div class="flex flex-wrap items-center gap-2">
                            <span class="font-semibold text-[hsl(var(--foreground))]">{{ row.name }}</span>
                            <label
                              v-if="row.autoCreate !== null"
                              class="inline-flex items-center gap-1.5 text-[10.5px] text-[hsl(var(--muted-foreground))] cursor-pointer"
                              title="命中新片后自动创建追剧任务"
                            >
                              <ToggleSwitch
                                :model-value="row.autoCreate"
                                :disabled="!canWrite"
                                @update:model-value="(v: boolean) => handleToggleAutoCreate(row, v)"
                              />
                              <span>自动建任务</span>
                            </label>
                          </div>
                          <div class="mt-0.5 truncate font-mono text-[11px] text-[hsl(var(--foreground)/0.8)]" :title="row.summary">
                            {{ row.summary }}
                          </div>
                          <div class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">{{ row.metaText }}</div>
                        </td>
                        <td class="px-3 py-3 align-top">
                          <div v-if="row.errorText" class="max-w-xs truncate text-rose-500" :title="row.errorText">
                            {{ row.errorText }}
                          </div>
                          <button
                            v-else-if="row.source === 'douban' || row.source === 'keyword' || row.source === 'rss' || row.source === 'tmdb'"
                            type="button"
                            class="text-left text-[11px] text-[hsl(var(--muted-foreground))] underline decoration-dotted underline-offset-2 transition hover:text-[hsl(var(--primary))] cursor-pointer"
                            title="点击查看已匹配剧集预览"
                            @click="openPreviewModal(row)"
                          >
                            {{ row.statusText }}
                          </button>
                          <div v-else class="text-[11px] text-[hsl(var(--muted-foreground))]">
                            {{ row.statusText }}
                          </div>
                        </td>
                        <td class="whitespace-nowrap px-4 py-3 align-top text-right">
                          <div class="inline-flex items-center justify-end gap-1.5">
                            <Button
                              v-if="row.source === 'douban' || row.source === 'keyword' || row.source === 'rss' || row.source === 'tmdb'"
                              size="sm"
                              variant="ghost"
                              class="h-7 px-2 text-xs"
                              title="查看已匹配剧集预览"
                              @click="openPreviewModal(row)"
                            >
                              <Eye class="mr-1 h-3 w-3" />已匹配
                            </Button>
                            <Button
                              v-if="canWrite && row.source !== 'moviepilot'"
                              size="sm"
                              variant="ghost"
                              class="h-7 px-2 text-xs"
                              title="编辑订阅"
                              @click="openEditModal(row)"
                            >
                              <Pencil class="mr-1 h-3 w-3" />编辑
                            </Button>
                            <template v-if="row.source === 'magnet'">
                              <ToggleSwitch
                                v-if="row.enabled !== null"
                                :model-value="row.enabled"
                                :disabled="!canWrite"
                                class="mr-1"
                                @update:model-value="(v: boolean) => handleToggleMagnetEnabled(row, v)"
                              />
                              <Button size="sm" variant="outline" class="h-7 px-2.5 text-xs" :disabled="!canWrite || busyActionKey === `${row.uid}:dry`" @click="handleRunRow(row, true)">
                                预演
                              </Button>
                              <Button size="sm" class="h-7 px-2.5 text-xs" :disabled="!canWrite || busyActionKey === `${row.uid}:run`" @click="handleRunRow(row, false)">
                                <Play class="mr-1 h-3 w-3" />执行
                              </Button>
                            </template>
                            <template v-else-if="row.source === 'moviepilot'">
                              <Button
                                v-if="canWrite && !row.linkedTaskId"
                                size="sm"
                                variant="outline"
                                class="h-7 px-2.5 text-xs"
                                :disabled="busyActionKey === `${row.uid}:run`"
                                @click="handleRunRow(row)"
                              >
                                转追剧任务
                              </Button>
                            </template>
                            <template v-else>
                              <Button
                                size="sm"
                                variant="ghost"
                                class="h-7 px-2.5 text-xs"
                                :disabled="(row.source === 'douban' ? !canRun : !canWrite) || busyActionKey === `${row.uid}:run`"
                                @click="handleRunRow(row)"
                              >
                                <Loader2 v-if="busyActionKey === `${row.uid}:run`" class="mr-1 h-3 w-3 animate-spin" />
                                {{ row.source === 'keyword' ? '立即搜索' : row.source === 'rss' ? '立即抓取' : '立即同步' }}
                              </Button>
                            </template>
                            <Button
                              v-if="canWrite"
                              size="sm"
                              variant="ghost"
                              class="h-7 px-2 text-[hsl(var(--destructive))]"
                              title="删除订阅"
                              @click="askDeleteRow(row)"
                            >
                              <Trash2 class="h-3.5 w-3.5" />
                            </Button>
                          </div>
                        </td>
                      </tr>
                    </tbody>
                  </table>
                </div>
              </template>
            </div>
          </div>
        </PageFrame>
      </div>
    </div>

    <!-- 居中毛玻璃：新建自动订阅弹窗 -->
    <CreateSubscriptionModal
      v-if="createModalOpen"
      :open="createModalOpen"
      :initial-source="sourceFilter"
      @close="createModalOpen = false"
      @created="handleSubscriptionCreated"
    />

    <!-- 居中毛玻璃：编辑自动订阅弹窗 -->
    <EditSubscriptionModal
      :open="editModalOpen"
      :target="editTarget"
      @close="editModalOpen = false"
      @saved="loadAllSubscriptions"
    />

    <!-- 居中毛玻璃：已匹配剧集预览弹窗 -->
    <SubscriptionItemsPreviewModal
      :open="previewModalOpen"
      :target="previewTarget"
      :can-write="canWrite"
      @close="previewModalOpen = false"
      @updated="loadAllSubscriptions"
    />

    <!-- 居中毛玻璃：磁力搜索源配置弹窗 -->
    <MagnetSourcesModal
      :open="magnetSourcesModalOpen"
      :can-write="canWrite"
      @close="magnetSourcesModalOpen = false"
    />

    <!-- 删除确认弹窗 -->
    <AlertDialog :open="deleteTarget.open" @update:open="deleteTarget.open = $event">
      <AlertDialogContent class="rounded-[1.15rem] border-[hsl(var(--border))] bg-[hsl(var(--background))] sm:rounded-[1.15rem]">
        <AlertDialogHeader>
          <AlertDialogTitle>确认删除自动订阅</AlertDialogTitle>
          <AlertDialogDescription>
            确定要删除「{{ deleteTarget.row?.name }}」（{{ deleteTarget.row?.badgeLabel }}）吗？已创建的追剧任务与已转存文件不受影响。
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel class="rounded-full" @click="deleteTarget.open = false">取消</AlertDialogCancel>
          <AlertDialogAction class="rounded-full bg-red-600 hover:bg-red-700" :disabled="deleteTarget.busy" @click="confirmDeleteRow">
            {{ deleteTarget.busy ? '删除中...' : '确认删除' }}
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  </div>
</template>
