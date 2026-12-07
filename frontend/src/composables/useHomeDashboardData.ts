import { computed, reactive, ref, watch } from 'vue'
import { fetchCapacityOverview, fetchDramaOverview, fetchSystemOverview } from '@/api/dashboard'
import { refreshDriveAccountProfiles } from '@/api/extensions'
import { fetchTMDBDetail } from '@/api/media'
import { useTasksQuery } from '@/hooks/queries/tasks'
import { TASK_READ } from '@/constants/permissions'
import { useAuthStore } from '@/stores/auth'
import { formatBytes, formatPercent } from '@/lib/capacity'
import type { CapacityOverview, DramaOverview } from '@/types/dashboard'
import type { TMDBDetail } from '@/types/media'
import type { TaskItem } from '@/types/tasks'

const TMDB_POSTER_W154 = 'https://image.tmdb.org/t/p/w154'
const dtfBeijing = new Intl.DateTimeFormat('en-CA', {
  timeZone: 'Asia/Shanghai',
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
})

const dramaDays = ref(30)
const dramaLoading = ref(false)
const dramaRefreshing = ref(false)
const dramaOverview = ref<DramaOverview | null>(null)

const capacityLoading = ref(false)
const capacityRefreshing = ref(false)
const capacityOverview = ref<CapacityOverview | null>(null)

const systemOverview = ref<Record<string, any> | null>(null)
const tmdbDetailsById = reactive<Record<number, TMDBDetail | null | undefined>>({})
const tmdbDetailPromises: Record<number, Promise<TMDBDetail | null> | undefined> = {}

let initialized = false

function beijingDateStr(d: Date) {
  return dtfBeijing.format(d)
}

async function runWithConcurrency<T>(items: T[], limit: number, worker: (item: T) => Promise<void>) {
  const queue = [...items]
  const runOne = async () => {
    while (queue.length) {
      const it = queue.shift()
      if (it === undefined) return
      await worker(it)
    }
  }
  await Promise.all(Array.from({ length: Math.max(1, limit) }, () => runOne()))
}

export function useHomeDashboardData() {
  const auth = useAuthStore()
  const canReadTask = computed(() => auth.permissions.includes(TASK_READ))
  const { data: allTasks } = useTasksQuery(() => canReadTask.value)
  const dramaTasks = computed<TaskItem[]>(() => (allTasks.value || []).filter((t) => t.task_type === 'drama'))

  async function loadTMDBDetails() {
    if (!canReadTask.value) return
    const ids = Array.from(
      new Set(
        dramaTasks.value
          .filter((t) => String(t.tmdb_media_type || '').toLowerCase() === 'tv')
          .map((t) => Number(t.tmdb_id) || 0)
          .filter((n) => Number.isFinite(n) && n > 0),
      ),
    )
    if (!ids.length) return
    await runWithConcurrency(ids, 4, async (id) => {
      if (tmdbDetailsById[id] !== undefined) return
      if (!tmdbDetailPromises[id]) {
        tmdbDetailPromises[id] = fetchTMDBDetail('tv', id)
          .then((data) => data)
          .catch(() => null)
      }
      tmdbDetailsById[id] = await tmdbDetailPromises[id]
    })
  }

  async function loadDrama() {
    dramaLoading.value = true
    try {
      dramaOverview.value = await fetchDramaOverview(dramaDays.value)
      await loadTMDBDetails()
    } catch {
      // handled gracefully by empty states
    } finally {
      dramaLoading.value = false
    }
  }

  async function loadCapacity() {
    capacityLoading.value = true
    try {
      capacityOverview.value = await fetchCapacityOverview()
    } catch {
      // handled gracefully
    } finally {
      capacityLoading.value = false
    }
  }

  async function loadSystemOverview(refresh = false) {
    if (!canReadTask.value) return
    try {
      systemOverview.value = await fetchSystemOverview({ hours: 24, refresh })
    } catch {
      // optional summary endpoint
    }
  }

  async function ensureLoaded() {
    if (initialized) return
    initialized = true
    await Promise.all([loadDrama(), loadCapacity(), loadSystemOverview(false)])
  }

  async function refreshDrama() {
    dramaRefreshing.value = true
    try {
      await Promise.all([loadDrama(), loadSystemOverview(true)])
    } finally {
      dramaRefreshing.value = false
    }
  }

  async function refreshCapacity() {
    capacityRefreshing.value = true
    try {
      await refreshDriveAccountProfiles()
      await Promise.all([loadCapacity(), loadSystemOverview(true)])
    } finally {
      capacityRefreshing.value = false
    }
  }

  watch(
    () => dramaTasks.value.map((t) => `${t.id}:${t.tmdb_id || ''}`).join(','),
    () => {
      loadTMDBDetails()
    },
  )

  const activeTaskCount = computed(() => dramaTasks.value.filter((t) => t.enabled).length)

  const todayUpdateCount = computed(() => {
    const todayStr = beijingDateStr(new Date())
    let count = 0
    for (const task of dramaTasks.value) {
      const tmdbId = Number(task.tmdb_id) || 0
      if (!tmdbId) continue
      const airDate = String(tmdbDetailsById[tmdbId]?.data?.next_episode_to_air?.air_date || '').trim()
      if (airDate === todayStr) count += 1
    }
    return count
  })

  const monthSuccessCount = computed(() => Number(dramaOverview.value?.summary?.monthly_success_count ?? 0))

  const capacityUsageText = computed(() => formatPercent(capacityOverview.value?.summary?.usage_ratio))
  const capacityUsedShort = computed(() => {
    const used = capacityOverview.value?.summary?.total_used_space
    return used != null ? formatBytes(used) : '—'
  })

  const successRateText = computed(() => {
    const rate = dramaOverview.value?.summary?.success_rate
    if (rate == null || !Number.isFinite(Number(rate))) return '—'
    return `${(Number(rate) * 100).toFixed(1)}%`
  })

  const updateProgressStats = computed(() => {
    let latest = 0
    let behind = 0
    for (const t of dramaTasks.value) {
      const prog = t.drama_update_progress
      if (!prog?.available) continue
      if (prog.is_latest === true) latest += 1
      else if (prog.is_latest === false) behind += 1
    }
    const total = latest + behind
    return {
      latest,
      behind,
      total,
      rateText: total > 0 ? `${Math.round((latest / total) * 100)}%` : '—',
    }
  })

  function posterUrlForTask(task: TaskItem | undefined): string {
    if (!task) return ''
    const tmdbId = Number(task.tmdb_id) || 0
    if (!tmdbId) return ''
    const p = String(tmdbDetailsById[tmdbId]?.data?.poster_path || '').trim()
    return p ? `${TMDB_POSTER_W154}${p}` : ''
  }

  return {
    dramaDays,
    dramaLoading,
    dramaRefreshing,
    dramaOverview,
    capacityLoading,
    capacityRefreshing,
    capacityOverview,
    systemOverview,
    dramaTasks,
    tmdbDetailsById,
    activeTaskCount,
    todayUpdateCount,
    monthSuccessCount,
    capacityUsageText,
    capacityUsedShort,
    successRateText,
    updateProgressStats,
    posterUrlForTask,
    ensureLoaded,
    loadDrama,
    loadCapacity,
    loadSystemOverview,
    refreshDrama,
    refreshCapacity,
  }
}
