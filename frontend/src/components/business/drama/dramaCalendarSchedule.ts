import type { TMDBDetail } from '@/types/media'
import type { TaskItem } from '@/types/tasks'

export type WeekdayKey = 1 | 2 | 3 | 4 | 5 | 6 | 7
export type AiringSource = 'official' | 'estimated'

export type ExactEpisodeSlot = {
  dateKey: string
  seasonNumber: number
  episodeNumber: number
  episodeCode: string
  episodeTitle: string
  label: string
}

export type DramaScheduleModel = {
  task: TaskItem
  tmdbId: number | null
  title: string
  posterUrl: string
  fallbackEpisodeInfo: string
  progressPercent: number | null
  fallbackWeekdays: WeekdayKey[]
  nextAirDate: string | null
  exactByDate: Map<string, ExactEpisodeSlot[]>
  exactDatesSorted: string[]
  isEnded: boolean
}

export type CalendarEntry = {
  taskId: number
  tmdbId: number | null
  task: TaskItem
  title: string
  posterUrl: string
  episodeInfo: string
  episodeTitle: string
  progressPercent: number | null
  airSource: AiringSource
  airSourceLabel: '官方排期' | '推测更新'
  episodeCountOnDay: number
  episodes: ExactEpisodeSlot[]
}

const TMDB_IMAGE_BASE = 'https://image.tmdb.org/t/p/w200'

export function parseDateOnly(yyyyMMdd?: string | null): Date | null {
  const s = String(yyyyMMdd || '').trim().slice(0, 10)
  if (!/^\d{4}-\d{2}-\d{2}$/.test(s)) return null
  const [y, m, d] = s.split('-').map((x) => Number(x))
  if (!y || !m || !d || m < 1 || m > 12 || d < 1 || d > 31) return null
  const dt = new Date(y, m - 1, d)
  if (Number.isNaN(dt.getTime())) return null
  if (dt.getFullYear() !== y || dt.getMonth() !== m - 1 || dt.getDate() !== d) return null
  return dt
}

export function dateOnly(d: Date): Date {
  return new Date(d.getFullYear(), d.getMonth(), d.getDate())
}

export function formatYYYYMMDD(d: Date): string {
  const y = String(d.getFullYear())
  const m = String(d.getMonth() + 1).padStart(2, '0')
  const day = String(d.getDate()).padStart(2, '0')
  return `${y}-${m}-${day}`
}

export function isoWeekdayFromDate(d: Date): WeekdayKey {
  const js = d.getDay()
  return (((js + 6) % 7) + 1) as WeekdayKey
}

export function normalizeWeekdays(value: unknown): WeekdayKey[] {
  const arr = Array.isArray(value) ? value : []
  const days = arr
    .map((x) => Number(x))
    .filter((x) => Number.isInteger(x) && x >= 1 && x <= 7) as WeekdayKey[]
  return Array.from(new Set(days)).sort((a, b) => a - b) as WeekdayKey[]
}

export function formatEpisodeCode(seasonNumber?: number | null, episodeNumber?: number | null): string {
  const sn = Number(seasonNumber) || 0
  const en = Number(episodeNumber) || 0
  if (en <= 0) return ''
  return sn > 0 ? `S${String(sn).padStart(2, '0')}E${String(en).padStart(2, '0')}` : `第${en}集`
}

function cleanEpisodeTitle(raw: unknown, episodeNumber: number): string {
  const text = String(raw || '').trim()
  if (!text) return ''
  const compact = text.replace(/\s+/g, '').toLowerCase()
  if (compact === `第${episodeNumber}集` || compact === `episode${episodeNumber}` || compact === `ep${episodeNumber}`) {
    return ''
  }
  return text
}

export function formatDayEpisodesLabel(episodes: ExactEpisodeSlot[]): string {
  if (!episodes.length) return ''
  if (episodes.length === 1) return episodes[0].episodeCode
  const first = episodes[0]
  const last = episodes[episodes.length - 1]
  const sameSeason = episodes.every((e) => e.seasonNumber === first.seasonNumber && first.seasonNumber > 0)
  const consecutive =
    sameSeason &&
    episodes.every((e, i) => i === 0 || e.episodeNumber === episodes[i - 1].episodeNumber + 1)
  if (consecutive) {
    return `${first.episodeCode}–E${String(last.episodeNumber).padStart(2, '0')}`
  }
  return `${first.episodeCode} 等${episodes.length}集`
}

export function extractExactEpisodesByDate(
  detail: TMDBDetail | undefined,
  task?: TaskItem,
): Map<string, ExactEpisodeSlot[]> {
  const byDate = new Map<string, ExactEpisodeSlot[]>()
  const byEpisodeKey = new Map<string, ExactEpisodeSlot>()
  const data = detail?.data || {}

  const addSlot = (
    rawDate: unknown,
    rawSeason: unknown,
    rawEpisode: unknown,
    rawTitle: unknown,
    allowSpecial = false,
  ) => {
    const dt = parseDateOnly(typeof rawDate === 'string' ? rawDate : '')
    if (!dt) return
    const dateKey = formatYYYYMMDD(dt)
    const seasonNumber = Number(rawSeason) || 0
    const episodeNumber = Number(rawEpisode) || 0
    if (episodeNumber <= 0) return
    if (!allowSpecial && seasonNumber <= 0) return
    const epKey = `${seasonNumber}#${episodeNumber}`
    const prev = byEpisodeKey.get(epKey)
    const episodeCode = formatEpisodeCode(seasonNumber, episodeNumber)
    const episodeTitle = cleanEpisodeTitle(rawTitle, episodeNumber) || prev?.episodeTitle || ''
    byEpisodeKey.set(epKey, {
      dateKey,
      seasonNumber,
      episodeNumber,
      episodeCode,
      episodeTitle,
      label: episodeTitle ? `${episodeCode} · ${episodeTitle}` : episodeCode,
    })
  }

  const seasonsFull = Array.isArray(data?.seasons_full) ? data.seasons_full : []
  for (const season of seasonsFull) {
    if (!season || typeof season !== 'object') continue
    const sn = Number((season as any).season_number) || 0
    if (sn <= 0) continue
    const episodes = Array.isArray((season as any).episodes) ? (season as any).episodes : []
    for (const ep of episodes) {
      if (!ep || typeof ep !== 'object') continue
      addSlot(
        (ep as any).air_date,
        (ep as any).season_number ?? sn,
        (ep as any).episode_number,
        (ep as any).name,
      )
    }
  }

  // Top-level last/next episode snapshots supersede stale seasons_full air dates
  // for the same canonical (season_number, episode_number).
  const lastEp = data?.last_episode_to_air
  if (lastEp && typeof lastEp === 'object') {
    addSlot(lastEp.air_date, lastEp.season_number, lastEp.episode_number, lastEp.name, true)
  }
  const nextEp = data?.next_episode_to_air
  if (nextEp && typeof nextEp === 'object') {
    addSlot(nextEp.air_date, nextEp.season_number, nextEp.episode_number, nextEp.name, true)
  }

  for (const slot of byEpisodeKey.values()) {
    const list = byDate.get(slot.dateKey) || []
    list.push(slot)
    byDate.set(slot.dateKey, list)
  }

  // Sort episodes within each date ascending by season/episode
  for (const [key, list] of byDate.entries()) {
    list.sort((a, b) => a.seasonNumber - b.seasonNumber || a.episodeNumber - b.episodeNumber)
    byDate.set(key, list)
  }

  // Ensure task-cached next air date is marked even if full detail hasn't arrived
  if (!byDate.size && task?.tmdb_next_air_date) {
    const dt = parseDateOnly(task.tmdb_next_air_date)
    if (dt) {
      const dateKey = formatYYYYMMDD(dt)
      byDate.set(dateKey, [])
    }
  }

  return byDate
}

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

export function buildDramaSchedules(
  tasks: TaskItem[],
  detailsById: Record<number, TMDBDetail | undefined>,
): DramaScheduleModel[] {
  const list: DramaScheduleModel[] = []
  for (const task of tasks) {
    const tmdbId = Number(task.tmdb_id) || 0
    const mt = String(task.tmdb_media_type || '').toLowerCase()
    const detail = mt === 'tv' && tmdbId > 0 ? detailsById[tmdbId] : undefined
    const data = detail?.data || {}

    const exactByDate = extractExactEpisodesByDate(detail, task)
    const exactDatesSorted = Array.from(exactByDate.keys()).sort()

    const tmdbWeekdays = normalizeWeekdays(detail?.update_weekdays || detail?.episode_weekdays)
    const runWeekdays = normalizeWeekdays((task.extra as any)?.runweek)

    const nextAirDate = String(data?.next_episode_to_air?.air_date || task.tmdb_next_air_date || '').trim() || null
    let airDateWeekdays: WeekdayKey[] = []
    if (nextAirDate) {
      const d = parseDateOnly(nextAirDate)
      if (d) airDateWeekdays = [isoWeekdayFromDate(d)]
    }

    const fallbackWeekdays = tmdbWeekdays.length
      ? tmdbWeekdays
      : airDateWeekdays.length
        ? airDateWeekdays
        : runWeekdays

    if (!exactDatesSorted.length && !fallbackWeekdays.length) continue

    const name = String(data?.name || data?.title || '').trim()
    const title = name || String(task.taskname || '').trim() || `任务 #${task.id}`
    const posterPath = String(data?.poster_path || '').trim()
    const posterUrl = posterPath ? `${TMDB_IMAGE_BASE}${posterPath}` : ''

    let fallbackEpisodeInfo = ''
    if (!detail?.data) {
      const progress = task.drama_update_progress
      if (progress?.behind_episodes) fallbackEpisodeInfo = `落后 ${progress.behind_episodes} 集`
    } else if (data.next_episode_to_air?.episode_number) {
      fallbackEpisodeInfo = formatEpisodeCode(data.next_episode_to_air.season_number, data.next_episode_to_air.episode_number)
    } else if (data.last_episode_to_air?.episode_number) {
      fallbackEpisodeInfo = formatEpisodeCode(data.last_episode_to_air.season_number, data.last_episode_to_air.episode_number)
    } else {
      const total = tvTotalEpisodesFromDetail(data)
      const aired = tvAiredEpisodesFromDetail(data, total)
      if (aired != null && total != null) fallbackEpisodeInfo = `${aired}/${total}`
      else if (aired != null) fallbackEpisodeInfo = `已播 ${aired} 集`
    }

    const total = detail?.data ? tvTotalEpisodesFromDetail(detail.data) : null
    const aired = detail?.data ? tvAiredEpisodesFromDetail(detail.data, total) : null
    const progressPercent =
      aired != null && total != null && total > 0
        ? Math.max(0, Math.min(100, Math.floor((aired / total) * 100)))
        : null

    const status = String(data?.status || task.tmdb_status || '').trim().toLowerCase()
    const isEnded = status === 'ended' || status === 'canceled' || Boolean(task.tmdb_is_ended)

    list.push({
      task,
      tmdbId: mt === 'tv' && tmdbId > 0 ? tmdbId : null,
      title,
      posterUrl,
      fallbackEpisodeInfo,
      progressPercent,
      fallbackWeekdays,
      nextAirDate,
      exactByDate,
      exactDatesSorted,
      isEnded,
    })
  }
  return list
}

function hasExactCoverageForWindow(schedule: DramaScheduleModel, windowStartKey: string): boolean {
  if (!schedule.exactDatesSorted.length) return false
  // If any official episode date is on or after the window start, we have exact schedule authority
  // for this window (so don't spam coarse weekday guesses on non-airing days in this window).
  const latestExact = schedule.exactDatesSorted[schedule.exactDatesSorted.length - 1]
  return latestExact >= windowStartKey
}

export function buildEntriesForDates(
  schedules: DramaScheduleModel[],
  dates: Date[],
  filter?: (d: Date) => boolean,
): Map<string, CalendarEntry[]> {
  const by = new Map<string, CalendarEntry[]>()
  if (!dates.length) return by

  const eligible = filter ? dates.filter(filter) : dates
  if (!eligible.length) return by

  const windowStartKey = formatYYYYMMDD(dateOnly(eligible[0]))

  for (const s of schedules) {
    const exactCoversWindow = hasExactCoverageForWindow(s, windowStartKey)
    const hasExactInWindow = eligible.some((d) => s.exactByDate.has(formatYYYYMMDD(d)))

    for (const d of eligible) {
      const key = formatYYYYMMDD(d)
      const exactSlots = s.exactByDate.get(key)

      if (exactSlots !== undefined) {
        const list = by.get(key) || []
        if (list.some((e) => e.taskId === s.task.id)) continue
        const episodeInfo = exactSlots.length ? formatDayEpisodesLabel(exactSlots) : s.fallbackEpisodeInfo
        const episodeTitle = exactSlots.length === 1 ? exactSlots[0].episodeTitle : ''
        list.push({
          taskId: s.task.id,
          tmdbId: s.tmdbId,
          task: s.task,
          title: s.title,
          posterUrl: s.posterUrl,
          episodeInfo,
          episodeTitle,
          progressPercent: s.progressPercent,
          airSource: 'official',
          airSourceLabel: '官方排期',
          episodeCountOnDay: Math.max(1, exactSlots.length),
          episodes: exactSlots,
        })
        by.set(key, list)
        continue
      }

      // Skip coarse cadence guesses when official dates already govern this window or show has ended
      if (exactCoversWindow || hasExactInWindow || s.isEnded) continue

      const wd = isoWeekdayFromDate(d)
      if (!s.fallbackWeekdays.includes(wd)) continue

      const list = by.get(key) || []
      if (list.some((e) => e.taskId === s.task.id)) continue
      list.push({
        taskId: s.task.id,
        tmdbId: s.tmdbId,
        task: s.task,
        title: s.title,
        posterUrl: s.posterUrl,
        episodeInfo: s.fallbackEpisodeInfo,
        episodeTitle: '',
        progressPercent: s.progressPercent,
        airSource: 'estimated',
        airSourceLabel: '推测更新',
        episodeCountOnDay: 1,
        episodes: [],
      })
      by.set(key, list)
    }
  }

  return by
}
