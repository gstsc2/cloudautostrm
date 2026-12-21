<script setup lang="ts">
import BaseModal from '@/components/ui/BaseModal.vue'
import { ref, computed, reactive, watch } from 'vue'
import { useNow } from '@vueuse/core'
import { formatExecStatusLabel } from './dramaProgressDisplay'
import { useRouter } from 'vue-router'
import { useQueryClient } from '@tanstack/vue-query'
import {
  ChevronLeft,
  ChevronRight,
  CalendarDays,
  Play,
  ExternalLink,
  X,
  HardDrive,
  FolderOpen,
  Clock,
  Loader2,
} from 'lucide-vue-next'
import { useTasksQuery } from '@/hooks/queries/tasks'
import { fetchTMDBDetail } from '@/api/media'
import { runTask } from '@/api/tasks'
import { useToast } from '@/composables/useToast'
import { parseServerDate } from '@/lib/datetime'
import type { TMDBDetail } from '@/types/media'
import type { TaskItem } from '@/types/tasks'
import type { HomeWidgetSize } from '@/composables/useHomeLayout'

const props = withDefaults(
  defineProps<{
    size?: HomeWidgetSize
  }>(),
  {
    size: 'M',
  },
)

// ── Types ──
type WeekdayKey = 1 | 2 | 3 | 4 | 5 | 6 | 7

type CalendarEntry = {
  taskId: number
  tmdbId: number | null
  task: TaskItem
  title: string
  posterUrl: string
  episodeInfo: string
  progressPercent: number | null
}

// ── Constants ──
const TMDB_IMAGE_BASE = 'https://image.tmdb.org/t/p/w200'

const weekdayLabels: Array<{ key: WeekdayKey; label: string; short: string }> = [
  { key: 1, label: '周一', short: '一' },
  { key: 2, label: '周二', short: '二' },
  { key: 3, label: '周三', short: '三' },
  { key: 4, label: '周四', short: '四' },
  { key: 5, label: '周五', short: '五' },
  { key: 6, label: '周六', short: '六' },
  { key: 7, label: '周日', short: '日' },
]

const router = useRouter()
const queryClient = useQueryClient()
const { toast } = useToast()

// ── State ──
const viewMode = ref<'week' | 'month'>('week')
const now = useNow({ interval: 60_000 })
const todayStart = computed(() => dateOnly(now.value).getTime())
const weekOffset = ref(0)
const monthCursor = ref(startOfMonth(now.value))
const selectedMonthDate = ref<string>('')
const expandedDays = reactive<Record<string, boolean>>({})

watch([viewMode, weekOffset, monthCursor], () => {
  selectedMonthDate.value = ''
})

// ── Quick-Action Popover for Clicked Calendar Show ──
const activeEntry = ref<CalendarEntry | null>(null)
const runningActiveTask = ref(false)

function openEntry(entry: CalendarEntry) {
  activeEntry.value = entry
}

function closeEntry() {
  activeEntry.value = null
}

const activeLastExec = computed(() => {
  const execs = activeEntry.value?.task?.executions
  return Array.isArray(execs) && execs.length > 0 ? execs[0] : null
})

const lastExecLabel = computed(() => {
  const exec = activeLastExec.value
  if (!exec) return '尚未执行'
  const status = exec.status === 'skipped' ? '已跳过（无新增）' : formatExecStatusLabel(exec.status)
  return `${status} · ${formatShortTime(exec.finished_at || exec.started_at)}`
})

function formatShortTime(iso?: string | null): string {
  if (!iso) return '尚未执行'
  const d = parseServerDate(iso)
  if (!d) return String(iso).slice(0, 16)
  const mm = String(d.getMonth() + 1).padStart(2, '0')
  const dd = String(d.getDate()).padStart(2, '0')
  const hh = String(d.getHours()).padStart(2, '0')
  const mi = String(d.getMinutes()).padStart(2, '0')
  return `${mm}-${dd} ${hh}:${mi}`
}

async function handleRunActiveTask() {
  const entry = activeEntry.value
  if (!entry || runningActiveTask.value) return
  runningActiveTask.value = true
  try {
    await runTask(entry.taskId)
    toast.success(`已触发追更任务「${entry.title}」`, {
      description: '后台正在执行转存，稍后可在运行日志查看明细。',
    })
    queryClient.invalidateQueries({ queryKey: ['tasks'] })
  } catch (e: any) {
    toast.error(e?.message || `触发任务「${entry.title}」失败`)
  } finally {
    runningActiveTask.value = false
  }
}

function goActiveTaskConfig() {
  const entry = activeEntry.value
  if (!entry) return
  closeEntry()
  router.push({ path: '/tasks', query: { q: entry.task.taskname || entry.title } })
}

// TMDB detail cache (reactive)
const detailsById = reactive<Record<number, TMDBDetail | undefined>>({})
const tmdbLoading = ref(false)

const { data: tasks, isLoading: tasksLoading } = useTasksQuery()

// ── Utility functions ──
function parseDateOnly(yyyyMMdd: string): Date | null {
  const s = String(yyyyMMdd || '').trim()
  if (!/^\d{4}-\d{2}-\d{2}$/.test(s)) return null
  const [y, m, d] = s.split('-').map((x) => Number(x))
  const dt = new Date(y, (m || 1) - 1, d || 1)
  return Number.isNaN(dt.getTime()) ? null : dt
}

function dateOnly(d: Date): Date {
  return new Date(d.getFullYear(), d.getMonth(), d.getDate())
}

function formatYYYYMMDD(d: Date): string {
  const y = String(d.getFullYear())
  const m = String(d.getMonth() + 1).padStart(2, '0')
  const day = String(d.getDate()).padStart(2, '0')
  return `${y}-${m}-${day}`
}

function formatMMDD(d: Date): string {
  return `${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
}

function isoWeekdayFromDate(d: Date): WeekdayKey {
  const js = d.getDay()
  return (((js + 6) % 7) + 1) as WeekdayKey
}

function normalizeWeekdays(value: any): WeekdayKey[] {
  const arr = Array.isArray(value) ? value : []
  const days = arr.map((x: any) => Number(x)).filter((x: number) => x >= 1 && x <= 7) as WeekdayKey[]
  return Array.from(new Set(days)).sort((a, b) => a - b) as WeekdayKey[]
}

function isToday(date: Date): boolean {
  return date.getTime() === todayStart.value
}

// ── TMDB helpers ──
function tvTotalEpisodesFromDetail(data: any): number | null {
  const n = data?.number_of_episodes
  if (typeof n === 'number' && n > 0) return n
  const seasons = Array.isArray(data?.seasons) ? data.seasons : []
  const sum = seasons
    .filter((s: any) => s && Number(s.season_number) > 0)
    .reduce((acc: number, s: any) => acc + (Number(s.episode_count) || 0), 0)
  return sum > 0 ? sum : null
}

function tvAiredEpisodesFromDetail(data: any, total: number | null): number | null {
  const status = String(data?.status || '').toLowerCase()
  if (status === 'ended' && total && total > 0) return total
  const last = data?.last_episode_to_air
  if (!last) return null
  const seasonNumber = Number(last.season_number) || 0
  const episodeNumber = Number(last.episode_number) || 0
  if (seasonNumber <= 0 || episodeNumber <= 0) return null
  const seasons = Array.isArray(data?.seasons) ? data.seasons : []
  const prev = seasons
    .filter((s: any) => s && Number(s.season_number) > 0 && Number(s.season_number) < seasonNumber)
    .reduce((acc: number, s: any) => acc + (Number(s.episode_count) || 0), 0)
  const aired = prev + episodeNumber
  return aired > 0 ? aired : null
}

function displayTitle(task: TaskItem, detail: TMDBDetail | undefined): string {
  const data = detail?.data || {}
  const name = String(data?.name || data?.title || '').trim()
  return name || String(task.taskname || '').trim() || `任务 #${task.id}`
}

function posterUrlFromDetail(detail: TMDBDetail | undefined): string {
  const p = String(detail?.data?.poster_path || '').trim()
  return p ? `${TMDB_IMAGE_BASE}${p}` : ''
}

function nextAirDateFromDetail(detail: TMDBDetail | undefined): string | null {
  const d = detail?.data?.next_episode_to_air?.air_date
  return String(d || '').trim() || null
}

function episodeInfoFromDetail(task: TaskItem, detail: TMDBDetail | undefined): string {
  const data = detail?.data
  if (!data) {
    const progress = task.drama_update_progress
    if (progress?.behind_episodes) return `落后 ${progress.behind_episodes} 集`
    return ''
  }
  const next = data.next_episode_to_air
  const last = data.last_episode_to_air
  if (next?.episode_number) {
    const sn = Number(next.season_number) || 0
    const en = Number(next.episode_number) || 0
    return sn > 0 ? `S${String(sn).padStart(2, '0')}E${String(en).padStart(2, '0')}` : `第${en}集`
  }
  if (last?.episode_number) {
    const sn = Number(last.season_number) || 0
    const en = Number(last.episode_number) || 0
    return sn > 0 ? `S${String(sn).padStart(2, '0')}E${String(en).padStart(2, '0')}` : `第${en}集`
  }
  const total = tvTotalEpisodesFromDetail(data)
  const aired = tvAiredEpisodesFromDetail(data, total)
  if (aired != null && total != null) return `${aired}/${total}`
  if (aired != null) return `已播 ${aired} 集`
  return ''
}

function progressPercentFromDetail(data: any): number | null {
  const total = tvTotalEpisodesFromDetail(data)
  const aired = tvAiredEpisodesFromDetail(data, total)
  if (aired == null || total == null || total <= 0) return null
  return Math.max(0, Math.min(100, Math.floor((aired / total) * 100)))
}

// ── Week logic ──
// Week starts from TODAY (not Monday), showing today + next 6 days.
function getWeekStart(offset: number): Date {
  const start = new Date(todayStart.value)
  start.setDate(start.getDate() + offset * 7)
  return start
}

function weekdayLabelOf(d: Date): string {
  return weekdayLabels[isoWeekdayFromDate(d) - 1]?.label || ''
}

const weekStart = computed(() => getWeekStart(weekOffset.value))

const weekDates = computed(() =>
  Array.from({ length: 7 }, (_, i) => {
    const d = new Date(weekStart.value)
    d.setDate(d.getDate() + i)
    return d
  }),
)

const weekLabel = computed(() => {
  const s = weekDates.value[0]
  const e = weekDates.value[6]
  return `${formatMMDD(s)} — ${formatMMDD(e)}`
})

// ── Enabled drama tasks ──
const enabledDramaTasks = computed(() =>
  (tasks.value || []).filter((t) => t.task_type === 'drama' && t.enabled),
)

// ── Load TMDB details ──
async function loadTMDBDetails() {
  const tvTasks = enabledDramaTasks.value.filter(
    (t) => t.tmdb_id && String(t.tmdb_media_type || '').toLowerCase() === 'tv',
  )
  const ids = Array.from(new Set(tvTasks.map((t) => Number(t.tmdb_id) || 0).filter((x) => x > 0)))
  if (!ids.length) return

  tmdbLoading.value = true
  try {
    await Promise.all(
      ids.map(async (id) => {
        if (detailsById[id]) return
        try {
          detailsById[id] = await fetchTMDBDetail('tv', id)
        } catch {
          // ignore
        }
      }),
    )
  } finally {
    tmdbLoading.value = false
  }
}

watch(
  () => tasks.value,
  () => {
    if (tasks.value?.length) loadTMDBDetails()
  },
  { immediate: true },
)

// ── Schedule computation ──
type ScheduleItem = {
  task: TaskItem
  tmdbId: number | null
  title: string
  posterUrl: string
  episodeInfo: string
  progressPercent: number | null
  weekdays: WeekdayKey[]
  nextAirDate: string | null
}

const schedules = computed<ScheduleItem[]>(() => {
  const list: ScheduleItem[] = []
  for (const task of enabledDramaTasks.value) {
    const tmdbId = Number(task.tmdb_id) || 0
    const mt = String(task.tmdb_media_type || '').toLowerCase()
    const detail = mt === 'tv' && tmdbId > 0 ? detailsById[tmdbId] : undefined

    const tmdbWeekdays = normalizeWeekdays(detail?.update_weekdays || detail?.episode_weekdays)
    const runWeekdays = normalizeWeekdays((task.extra as any)?.runweek)

    let airDateWeekdays: WeekdayKey[] = []
    const airDate = nextAirDateFromDetail(detail)
    if (airDate) {
      const d = parseDateOnly(airDate)
      if (d) airDateWeekdays = [isoWeekdayFromDate(d)]
    }

    const days = tmdbWeekdays.length ? tmdbWeekdays : airDateWeekdays.length ? airDateWeekdays : runWeekdays
    if (!days.length) continue

    list.push({
      task,
      tmdbId: mt === 'tv' && tmdbId > 0 ? tmdbId : null,
      title: displayTitle(task, detail),
      posterUrl: posterUrlFromDetail(detail),
      episodeInfo: episodeInfoFromDetail(task, detail),
      progressPercent: detail?.data ? progressPercentFromDetail(detail.data) : null,
      weekdays: days,
      nextAirDate: airDate,
    })
  }
  return list
})

// ── Week entries (grouped by date) ──
const weekEntriesByDate = computed(() => {
  const by = new Map<string, CalendarEntry[]>()
  const start = dateOnly(weekDates.value[0])
  const end = dateOnly(weekDates.value[6])

  for (const s of schedules.value) {
    for (const d of weekDates.value) {
      const dd = dateOnly(d)
      if (dd.getTime() < start.getTime() || dd.getTime() > end.getTime()) continue
      const wd = isoWeekdayFromDate(d)
      if (!s.weekdays.includes(wd)) continue

      const key = formatYYYYMMDD(d)
      if (!by.has(key)) by.set(key, [])
      const list = by.get(key)!
      if (list.some((e) => e.taskId === s.task.id)) continue
      list.push({
        taskId: s.task.id,
        tmdbId: s.tmdbId,
        task: s.task,
        title: s.title,
        posterUrl: s.posterUrl,
        episodeInfo: s.episodeInfo,
        progressPercent: s.progressPercent,
      })
    }
  }

  return by
})

const todayCount = computed(() => {
  const weekday = isoWeekdayFromDate(new Date(todayStart.value))
  const ids = new Set<number>()
  for (const { task, weekdays } of schedules.value) {
    if (weekdays.includes(weekday)) ids.add(task.id)
  }
  return ids.size
})

const weekTotalCount = computed(() => {
  let total = 0
  for (const d of weekDates.value) {
    total += (weekEntriesByDate.value.get(formatYYYYMMDD(d)) || []).length
  }
  return total
})

const maxItemsPerDay = computed(() => {
  if (props.size === 'S') return 1
  if (props.size === 'L') return 99
  return 2
})

const dayMinHeightClass = computed(() => {
  if (props.size === 'S') return 'min-h-[82px]'
  if (props.size === 'L') return 'min-h-[158px]'
  return 'min-h-[108px]'
})

function visibleEntriesForDay(key: string): CalendarEntry[] {
  const all = weekEntriesByDate.value.get(key) || []
  if (expandedDays[key] || props.size === 'L') return all
  return all.slice(0, maxItemsPerDay.value)
}

function hiddenCountForDay(key: string): number {
  const all = weekEntriesByDate.value.get(key) || []
  if (expandedDays[key] || props.size === 'L') return 0
  return Math.max(0, all.length - maxItemsPerDay.value)
}

function toggleExpandDay(key: string) {
  expandedDays[key] = !expandedDays[key]
}

// ── Month logic ──
function startOfMonth(d: Date) {
  return new Date(d.getFullYear(), d.getMonth(), 1)
}
function endOfMonth(d: Date) {
  return new Date(d.getFullYear(), d.getMonth() + 1, 0)
}
function addMonths(d: Date, delta: number) {
  return new Date(d.getFullYear(), d.getMonth() + delta, 1)
}

const monthTitle = computed(() => {
  const d = monthCursor.value
  return `${d.getFullYear()}年${d.getMonth() + 1}月`
})

const monthGridDates = computed(() => {
  const first = startOfMonth(monthCursor.value)
  const last = endOfMonth(monthCursor.value)
  const start = new Date(first)
  start.setDate(start.getDate() - (isoWeekdayFromDate(start) - 1))
  const end = new Date(last)
  end.setDate(end.getDate() + (7 - isoWeekdayFromDate(end)))
  const out: Date[] = []
  const d = new Date(start)
  while (d.getTime() <= end.getTime()) {
    out.push(new Date(d))
    d.setDate(d.getDate() + 1)
  }
  return out
})

const monthEntriesByDate = computed(() => {
  const cur = monthCursor.value
  const by = new Map<string, CalendarEntry[]>()
  const mStart = startOfMonth(cur)
  const mEnd = endOfMonth(cur)

  for (const s of schedules.value) {
    for (const d of monthGridDates.value) {
      if (d.getFullYear() !== cur.getFullYear() || d.getMonth() !== cur.getMonth()) continue
      const wd = isoWeekdayFromDate(d)
      if (!s.weekdays.includes(wd)) continue
      if (d.getTime() < mStart.getTime() || d.getTime() > mEnd.getTime()) continue

      const key = formatYYYYMMDD(d)
      if (!by.has(key)) by.set(key, [])
      const list = by.get(key)!
      if (list.some((e) => e.taskId === s.task.id)) continue
      list.push({
        taskId: s.task.id,
        tmdbId: s.tmdbId,
        task: s.task,
        title: s.title,
        posterUrl: s.posterUrl,
        episodeInfo: s.episodeInfo,
        progressPercent: s.progressPercent,
      })
    }
  }

  return by
})

const monthCells = computed(() => {
  const cur = monthCursor.value
  return monthGridDates.value.map((d) => {
    const key = formatYYYYMMDD(d)
    const list = monthEntriesByDate.value.get(key) || []
    const inMonth = d.getFullYear() === cur.getFullYear() && d.getMonth() === cur.getMonth()
    const display = list.slice(0, 3)
    return {
      key,
      date: d,
      day: d.getDate(),
      inMonth,
      isToday: isToday(d),
      items: display,
      total: list.length,
      more: Math.max(0, list.length - 3),
    }
  })
})

const selectedMonthItems = computed(() =>
  selectedMonthDate.value ? monthEntriesByDate.value.get(selectedMonthDate.value) || [] : [],
)

const selectedMonthTitle = computed(() => {
  if (!selectedMonthDate.value) return ''
  const d = parseDateOnly(selectedMonthDate.value)
  return d ? `${d.getMonth() + 1}月${d.getDate()}日` : ''
})

function selectMonthCell(key: string) {
  selectedMonthDate.value = selectedMonthDate.value === key ? '' : key
}

// ── Navigation ──
function prevWeek() { weekOffset.value-- }
function nextWeek() { weekOffset.value++ }
function goToday() {
  weekOffset.value = 0
  monthCursor.value = startOfMonth(new Date())
}
function prevMonth() { monthCursor.value = addMonths(monthCursor.value, -1) }
function nextMonth() { monthCursor.value = addMonths(monthCursor.value, 1) }

const isLoading = computed(() => tasksLoading.value || tmdbLoading.value)
const totalShows = computed(() => schedules.value.length)
</script>

<template>
  <section
    class="rounded-[20px] border border-[var(--apple-hairline)] bg-[hsl(var(--card))] shadow-[var(--mp-card-shadow)] transition-all"
    :class="props.size === 'S' ? 'px-4 py-3' : props.size === 'L' ? 'px-5 py-4.5' : 'px-4.5 py-3.5'"
  >
    <!-- Top Bar: Title + Badges + Segmented Switch + Nav -->
    <div class="flex flex-wrap items-center justify-between gap-2.5 mb-3">
      <div class="flex flex-wrap items-center gap-2 min-w-0">
        <div class="inline-flex items-center gap-1.5">
          <CalendarDays class="h-4 w-4 text-[var(--apple-gold)] shrink-0" />
          <h2 class="text-[15px] font-semibold tracking-tight text-[hsl(var(--foreground))]">
            追剧日历
          </h2>
        </div>

        <span
          class="inline-flex items-center rounded-full px-2 py-0.5 text-[11px] font-semibold tabular-nums"
          style="background: var(--apple-gold-soft); color: var(--apple-gold)"
        >
          今日 {{ todayCount }} 部
        </span>
        <span
          class="inline-flex items-center rounded-full px-2 py-0.5 text-[11px] font-medium tabular-nums text-[hsl(var(--muted-foreground))]"
          style="background: var(--apple-recessed)"
        >
          本周 {{ weekTotalCount }} 集
        </span>
        <span class="hidden sm:inline text-[11.5px] text-[hsl(var(--muted-foreground))]">
          · {{ viewMode === 'week' ? weekLabel : monthTitle }} · 在追 {{ totalShows }} 部
        </span>
      </div>
      <p class="w-full text-xs text-[hsl(var(--muted-foreground))]">
        按 TMDB 首播与更新日自动排布当前已启用的追剧任务，点击具体剧目可快速查看进度或触发一次转存。
      </p>

      <div class="flex items-center gap-2">
        <!-- Apple Segmented View Switch -->
        <div
          class="inline-flex items-center rounded-full p-[3px] border border-[var(--apple-hairline)]"
          style="background: var(--apple-recessed)"
        >
          <button
            type="button"
            class="px-2.5 py-1 rounded-full text-[11.5px] font-medium transition-all"
            :class="viewMode === 'week'
              ? 'bg-[var(--apple-pill-active)] text-[hsl(var(--foreground))] shadow-sm'
              : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
            @click="viewMode = 'week'"
          >
            周视图
          </button>
          <button
            type="button"
            class="px-2.5 py-1 rounded-full text-[11.5px] font-medium transition-all"
            :class="viewMode === 'month'
              ? 'bg-[var(--apple-pill-active)] text-[hsl(var(--foreground))] shadow-sm'
              : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
            @click="viewMode = 'month'"
          >
            月视图
          </button>
        </div>

        <!-- Compact ‹ 今天 › Nav Pill -->
        <div
          class="inline-flex items-center rounded-full p-[3px] border border-[var(--apple-hairline)]"
          style="background: var(--apple-recessed)"
        >
          <button
            type="button"
            class="h-8 w-8 sm:h-6 sm:w-6 inline-flex items-center justify-center rounded-full text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] hover:bg-[var(--apple-pill-active)] transition-colors cursor-pointer"
            title="上一周期"
            @click="viewMode === 'week' ? prevWeek() : prevMonth()"
          >
            <ChevronLeft class="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            class="px-2.5 h-8 sm:h-6 rounded-full text-[11.5px] font-medium text-[hsl(var(--foreground))] hover:bg-[var(--apple-pill-active)] transition-colors cursor-pointer"
            @click="goToday"
          >
            今天
          </button>
          <button
            type="button"
            class="h-8 w-8 sm:h-6 sm:w-6 inline-flex items-center justify-center rounded-full text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] hover:bg-[var(--apple-pill-active)] transition-colors cursor-pointer"
            title="下一周期"
            @click="viewMode === 'week' ? nextWeek() : nextMonth()"
          >
            <ChevronRight class="h-3.5 w-3.5" />
          </button>
        </div>
      </div>
    </div>

    <!-- Loading Skeleton -->
    <div v-if="isLoading && !schedules.length" class="grid grid-cols-2 sm:grid-cols-4 xl:grid-cols-7 gap-2">
      <div
        v-for="i in 7"
        :key="i"
        class="h-[108px] animate-pulse rounded-[14px] bg-[hsl(var(--muted)/.6)]"
      />
    </div>

    <!-- Empty State when 0 drama schedules exist (avoids 790px dead mobile scroll of 7 empty boxes) -->
    <div
      v-else-if="!schedules.length"
      class="flex flex-col items-center justify-center gap-2 rounded-[14px] border border-dashed border-[var(--apple-hairline)] bg-[var(--apple-recessed)]/55 py-7 px-4 text-center"
    >
      <CalendarDays class="h-7 w-7 text-[hsl(var(--muted-foreground)/0.55)]" />
      <div class="text-xs font-medium text-[hsl(var(--foreground))]">当前暂无在追剧集排期</div>
      <p class="max-w-sm text-[11px] text-[hsl(var(--muted-foreground))]">
        创建绑定 TMDB 的追剧任务后，这里会自动按周/月排布近期更新集数与进度。
      </p>
      <div class="mt-1 flex flex-wrap items-center justify-center gap-2">
        <button
          type="button"
          class="rounded-full bg-[hsl(var(--primary))] px-3.5 py-1.5 text-xs font-medium text-[hsl(var(--primary-foreground))] hover:opacity-90 cursor-pointer"
          @click="router.push('/discover')"
        >
          去影视发现挑片
        </button>
        <button
          type="button"
          class="rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3.5 py-1.5 text-xs font-medium text-[hsl(var(--foreground))] hover:bg-[hsl(var(--accent))] cursor-pointer"
          @click="router.push('/tasks')"
        >
          管理追剧任务
        </button>
      </div>
    </div>

    <!-- ═══════════ WEEK VIEW: Compact 7-Column Horizontal Strip ═══════════ -->
    <div
      v-else-if="viewMode === 'week'"
      class="grid grid-cols-1 sm:grid-cols-2 md:grid-cols-4 xl:grid-cols-7 gap-2"
    >
      <div
        v-for="date in weekDates"
        :key="formatYYYYMMDD(date)"
        class="rounded-[14px] border p-2 flex flex-col transition-all"
        :class="[
          dayMinHeightClass,
          isToday(date)
            ? 'border-[var(--apple-gold-ring)] bg-[hsl(var(--card))] shadow-[0_6px_18px_-10px_rgba(182,134,52,0.35)] ring-1 ring-[var(--apple-gold-soft)]'
            : 'border-[var(--apple-hairline)] bg-[var(--apple-recessed)]/75 hover:bg-[hsl(var(--card))]',
        ]"
      >
        <!-- Day Header -->
        <div class="flex items-baseline justify-between gap-1 mb-1.5 px-0.5">
          <div class="flex items-baseline gap-1 min-w-0">
            <span
              class="text-[11px] font-semibold"
              :class="isToday(date) ? 'text-[var(--apple-gold)]' : 'text-[hsl(var(--muted-foreground))]'"
            >
              {{ isToday(date) ? '今天' : weekdayLabelOf(date) }}
            </span>
            <span
              class="text-[13px] font-semibold tabular-nums leading-none"
              :class="isToday(date) ? 'text-[var(--apple-gold)]' : 'text-[hsl(var(--foreground))]'"
            >
              {{ String(date.getDate()).padStart(2, '0') }}
            </span>
          </div>
          <span
            v-if="(weekEntriesByDate.get(formatYYYYMMDD(date)) || []).length > 0"
            class="text-[10px] font-medium tabular-nums"
            :class="isToday(date) ? 'text-[var(--apple-gold)]' : 'text-[hsl(var(--muted-foreground))]'"
          >
            {{ (weekEntriesByDate.get(formatYYYYMMDD(date)) || []).length }}部
          </span>
        </div>

        <!-- Show Mini Cards -->
        <div
          v-if="(weekEntriesByDate.get(formatYYYYMMDD(date)) || []).length > 0"
          class="flex flex-col gap-1 flex-1"
        >
          <button
            v-for="entry in visibleEntriesForDay(formatYYYYMMDD(date))"
            :key="entry.taskId"
            type="button"
            class="flex w-full items-center gap-1.5 rounded-[10px] border border-[var(--apple-hairline)] bg-[hsl(var(--card))] px-1.5 py-1 text-left transition-all hover:border-[var(--apple-gold-ring)] hover:shadow-xs cursor-pointer"
            :title="`${entry.title}${entry.episodeInfo ? ' · ' + entry.episodeInfo : ''}（点击查看详情与立即追更）`"
            @click.stop="openEntry(entry)"
          >
            <!-- Mini Poster 20x27 -->
            <div class="relative w-[20px] h-[27px] rounded-[4px] overflow-hidden bg-[hsl(var(--muted))] shrink-0">
              <img
                v-if="entry.posterUrl"
                :src="entry.posterUrl"
                :alt="entry.title"
                class="w-full h-full object-cover"
                loading="lazy"
              />
              <div
                v-else
                class="w-full h-full flex items-center justify-center text-[9px] font-bold text-[hsl(var(--muted-foreground))]"
                style="background: var(--apple-gold-soft)"
              >
                {{ entry.title[0] || '?' }}
              </div>
              <div
                v-if="entry.progressPercent != null"
                class="absolute bottom-0 left-0 right-0 h-[2px] bg-black/25"
              >
                <div
                  class="h-full bg-emerald-500"
                  :style="{ width: `${entry.progressPercent}%` }"
                />
              </div>
            </div>

            <!-- Title & Episode -->
            <div class="min-w-0 flex-1 leading-tight">
              <div class="text-[11px] font-medium truncate text-[hsl(var(--foreground))]">
                {{ entry.title }}
              </div>
              <div
                v-if="entry.episodeInfo"
                class="text-[9.5px] truncate tabular-nums text-[hsl(var(--muted-foreground))] mt-[1px]"
              >
                {{ entry.episodeInfo }}
              </div>
            </div>
          </button>

          <!-- Inline Expand / Collapse More -->
          <button
            v-if="hiddenCountForDay(formatYYYYMMDD(date)) > 0"
            type="button"
            class="mt-auto pt-0.5 text-center text-[10.5px] font-semibold text-[var(--apple-gold)] hover:underline cursor-pointer"
            @click="toggleExpandDay(formatYYYYMMDD(date))"
          >
            +{{ hiddenCountForDay(formatYYYYMMDD(date)) }} 部更多
          </button>
          <button
            v-else-if="expandedDays[formatYYYYMMDD(date)] && (weekEntriesByDate.get(formatYYYYMMDD(date)) || []).length > maxItemsPerDay && props.size !== 'L'"
            type="button"
            class="mt-auto pt-0.5 text-center text-[10px] font-medium text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
            @click="toggleExpandDay(formatYYYYMMDD(date))"
          >
            收起
          </button>
        </div>

        <!-- Empty Day -->
        <div
          v-else
          class="flex-1 flex items-center justify-center text-[11px] text-[hsl(var(--muted-foreground)/.5)] select-none"
        >
          —
        </div>
      </div>
    </div>

    <!-- ═══════════ MONTH VIEW ═══════════ -->
    <div v-else class="space-y-2">
      <!-- Weekday headers -->
      <div class="grid grid-cols-7 gap-1.5">
        <div
          v-for="w in weekdayLabels"
          :key="w.key"
          class="text-center text-[11px] font-medium text-[hsl(var(--muted-foreground))] py-1"
        >
          {{ w.label }}
        </div>
      </div>

      <!-- Calendar grid -->
      <div class="grid grid-cols-7 gap-1.5">
        <div
          v-for="cell in monthCells"
          :key="cell.key"
          class="min-h-[5.25rem] sm:min-h-[6.5rem] rounded-[12px] border p-1.5 flex flex-col gap-1 transition-all"
          :class="[
            cell.inMonth ? 'cursor-pointer' : 'opacity-30 border-transparent',
            cell.isToday
              ? 'border-[var(--apple-gold-ring)] ring-1 ring-[var(--apple-gold-soft)] bg-[hsl(var(--card))]'
              : 'border-[var(--apple-hairline)] bg-[var(--apple-recessed)]/50 hover:bg-[hsl(var(--card))]',
            selectedMonthDate === cell.key ? 'ring-2 ring-[var(--apple-gold-ring)]' : '',
          ]"
          @click="cell.inMonth && selectMonthCell(cell.key)"
        >
          <div class="flex items-center justify-between">
            <span
              class="text-xs font-semibold tabular-nums"
              :class="cell.isToday ? 'text-[var(--apple-gold)]' : 'text-[hsl(var(--foreground))]'"
            >
              {{ cell.day }}
            </span>
            <span
              v-if="cell.total > 0"
              class="text-[9.5px] px-1.5 rounded-full font-semibold tabular-nums"
              style="background: var(--apple-gold-soft); color: var(--apple-gold)"
            >
              {{ cell.total }}
            </span>
          </div>

          <div class="hidden sm:flex flex-col gap-0.5 flex-1 overflow-hidden">
            <div
              v-for="item in cell.items"
              :key="item.taskId"
              class="flex items-center gap-1 min-w-0"
            >
              <div class="w-3.5 h-[18px] rounded-[3px] overflow-hidden shrink-0 bg-[hsl(var(--muted))]">
                <img v-if="item.posterUrl" :src="item.posterUrl" class="w-full h-full object-cover" loading="lazy" />
                <div v-else class="w-full h-full flex items-center justify-center text-[7px] font-bold" style="background: var(--apple-gold-soft)">
                  {{ item.title[0] }}
                </div>
              </div>
              <span class="text-[10px] truncate text-[hsl(var(--foreground))]">{{ item.title }}</span>
            </div>
            <span v-if="cell.more > 0" class="text-[9.5px] text-[var(--apple-gold)] font-medium">
              +{{ cell.more }} 更多
            </span>
          </div>

          <div class="sm:hidden flex items-center gap-0.5 mt-auto">
            <div v-if="cell.total > 0" class="w-1.5 h-1.5 rounded-full bg-[var(--apple-gold)]" />
          </div>
        </div>
      </div>

      <!-- Selected date detail panel -->
      <Transition name="slide-down">
        <div
          v-if="selectedMonthDate && selectedMonthItems.length"
          class="rounded-[14px] border border-[var(--apple-hairline)] bg-[var(--apple-recessed)]/60 p-3 space-y-2"
        >
          <div class="flex items-center justify-between">
            <span class="text-xs font-semibold text-[hsl(var(--foreground))]">{{ selectedMonthTitle }}</span>
            <span class="text-[11px] text-[hsl(var(--muted-foreground))]">{{ selectedMonthItems.length }} 部更新</span>
          </div>
          <div class="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-6 gap-2">
            <button
              v-for="entry in selectedMonthItems"
              :key="entry.taskId"
              type="button"
              class="flex flex-col items-center gap-1 p-2 rounded-[10px] bg-[hsl(var(--card))] border border-[var(--apple-hairline)] hover:border-[var(--apple-gold-ring)] transition-all cursor-pointer"
              @click="openEntry(entry)"
            >
              <div class="relative w-12 h-[4.25rem] rounded-[6px] overflow-hidden bg-[hsl(var(--muted))]">
                <img v-if="entry.posterUrl" :src="entry.posterUrl" class="w-full h-full object-cover" loading="lazy" />
                <div
                  v-else
                  class="w-full h-full flex items-center justify-center text-base font-bold text-[hsl(var(--muted-foreground))]"
                  style="background: var(--apple-gold-soft)"
                >
                  {{ entry.title[0] || '?' }}
                </div>
                <div
                  v-if="entry.progressPercent != null"
                  class="absolute bottom-0 left-0 right-0 h-1 bg-black/25"
                >
                  <div class="h-full bg-emerald-500" :style="{ width: `${entry.progressPercent}%` }" />
                </div>
              </div>
              <span class="text-[11px] text-center font-medium truncate w-full">{{ entry.title }}</span>
              <span v-if="entry.episodeInfo" class="text-[9.5px] text-[hsl(var(--muted-foreground))] truncate w-full text-center">
                {{ entry.episodeInfo }}
              </span>
            </button>
          </div>
        </div>
        <div
          v-else-if="selectedMonthDate"
          class="rounded-[14px] border border-[var(--apple-hairline)] bg-[var(--apple-recessed)]/50 p-3 text-center text-xs text-[hsl(var(--muted-foreground))]"
        >
          {{ selectedMonthTitle }} 当天无更新
        </div>
      </Transition>
    </div>

    <!-- Quick-Action Popover Modal for Clicked Calendar Show -->
    <BaseModal
      :open="Boolean(activeEntry)"
      hide-header
      width="max-w-[420px]"
      z-class="z-[90]"
      content-class="p-5"
      @close="closeEntry"
    >
      <template v-if="activeEntry">
          <div class="flex items-start gap-3.5">
            <div class="relative h-[86px] w-[60px] shrink-0 overflow-hidden rounded-[10px] bg-[hsl(var(--muted))] shadow-sm">
              <img
                v-if="activeEntry.posterUrl"
                :src="activeEntry.posterUrl"
                :alt="activeEntry.title"
                class="h-full w-full object-cover"
              />
              <div
                v-else
                class="flex h-full w-full items-center justify-center text-xl font-bold text-[var(--apple-gold)]"
                style="background: var(--apple-gold-soft)"
              >
                {{ activeEntry.title[0] || '?' }}
              </div>
            </div>

            <div class="min-w-0 flex-1">
              <div class="flex items-start justify-between gap-2">
                <h3 class="truncate text-base font-bold text-[hsl(var(--foreground))]">
                  {{ activeEntry.title }}
                </h3>
                <button
                  type="button"
                  class="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-full text-[hsl(var(--muted-foreground))] hover:bg-[var(--apple-recessed)] hover:text-[hsl(var(--foreground))] cursor-pointer"
                  @click="closeEntry"
                >
                  <X class="h-4 w-4" />
                </button>
              </div>

              <div class="mt-1 flex flex-wrap items-center gap-1.5">
                <span
                  v-if="activeEntry.episodeInfo"
                  class="rounded-full px-2 py-0.5 text-[11px] font-semibold"
                  style="background: var(--apple-gold-soft); color: var(--apple-gold)"
                >
                  {{ activeEntry.episodeInfo }}
                </span>
                <span
                  v-if="activeEntry.task.drama_update_progress?.behind_episodes"
                  class="rounded-full bg-amber-500/12 px-2 py-0.5 text-[11px] font-medium text-amber-700 dark:text-amber-300"
                >
                  待补 {{ activeEntry.task.drama_update_progress.behind_episodes }} 集
                </span>
              </div>

              <div v-if="activeEntry.progressPercent != null" class="mt-2.5">
                <div class="flex justify-between text-[11px] text-[hsl(var(--muted-foreground))]">
                  <span>播出进度</span>
                  <span class="tabular-nums font-medium">{{ activeEntry.progressPercent }}%</span>
                </div>
                <div class="mt-1 h-1.5 w-full overflow-hidden rounded-full bg-[var(--apple-recessed)]">
                  <div
                    class="h-full rounded-full bg-emerald-500 transition-all"
                    :style="{ width: `${activeEntry.progressPercent}%` }"
                  />
                </div>
              </div>
            </div>
          </div>

          <div class="mt-4 space-y-2 rounded-2xl border border-[var(--apple-hairline)] bg-[var(--apple-recessed)]/65 p-3 text-xs">
            <div class="flex items-center justify-between gap-2">
              <span class="inline-flex items-center gap-1.5 text-[hsl(var(--muted-foreground))]">
                <HardDrive class="h-3.5 w-3.5" />
                目标网盘
              </span>
              <span class="truncate font-medium text-[hsl(var(--foreground))]">
                {{ activeEntry.task.account_name || '按优先级自动选择' }}
              </span>
            </div>
            <div class="flex items-center justify-between gap-2">
              <span class="inline-flex items-center gap-1.5 text-[hsl(var(--muted-foreground))]">
                <FolderOpen class="h-3.5 w-3.5" />
                入库路径
              </span>
              <span class="truncate max-w-[240px] font-mono text-[11px] text-[hsl(var(--foreground))]" :title="activeEntry.task.savepath">
                {{ activeEntry.task.savepath || '/' }}
              </span>
            </div>
            <div class="flex items-center justify-between gap-2">
              <span class="inline-flex items-center gap-1.5 text-[hsl(var(--muted-foreground))]">
                <Clock class="h-3.5 w-3.5" />
                最近执行
              </span>
              <span class="tabular-nums text-[hsl(var(--foreground))]">
                {{ lastExecLabel }}
              </span>
            </div>
          </div>

          <div class="mt-4 flex items-center justify-end gap-2">
            <button
              type="button"
              class="inline-flex items-center gap-1.5 rounded-full border border-[var(--apple-hairline)] bg-[hsl(var(--card))] px-3.5 py-2 text-xs font-medium text-[hsl(var(--foreground))] hover:bg-[var(--apple-recessed)] transition cursor-pointer"
              @click="goActiveTaskConfig"
            >
              <ExternalLink class="h-3.5 w-3.5" />
              跳转任务配置
            </button>
            <button
              type="button"
              :disabled="runningActiveTask"
              class="inline-flex items-center gap-1.5 rounded-full bg-[hsl(var(--foreground))] px-4 py-2 text-xs font-semibold text-[hsl(var(--background))] hover:opacity-90 disabled:opacity-60 transition cursor-pointer"
              @click="handleRunActiveTask"
            >
              <Loader2 v-if="runningActiveTask" class="h-3.5 w-3.5 animate-spin" />
              <Play v-else class="h-3.5 w-3.5" />
              {{ runningActiveTask ? '执行中...' : '立即执行一次' }}
            </button>
          </div>
        </template>
    </BaseModal>
  </section>
</template>

<style scoped>
.slide-down-enter-active,
.slide-down-leave-active {
  transition: all 0.2s ease;
}
.slide-down-enter-from,
.slide-down-leave-to {
  opacity: 0;
  transform: translateY(-6px);
}
</style>
