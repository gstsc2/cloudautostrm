import { afterEach, describe, expect, it, vi } from 'vitest'
import * as Vue from 'vue'
import { compileScript, compileTemplate, parse } from 'vue/compiler-sfc'
import { VueQueryPlugin } from '@tanstack/vue-query'
import ts from 'typescript'
import { renderer, root } from '@/components/business/settings/dl302/__tests__/workbenchHost'
import DramaCalendar from '../DramaCalendar.vue'
import dramaCalendarSource from '../DramaCalendar.vue?raw'
import {
  buildDramaSchedules,
  buildEntriesForDates,
  formatDayEpisodesLabel,
  formatYYYYMMDD,
  parseDateOnly,
} from '../dramaCalendarSchedule'
import type { TMDBDetail } from '@/types/media'
import type { TaskItem } from '@/types/tasks'

const { get, error } = vi.hoisted(() => ({ get: vi.fn(), error: vi.fn() }))
vi.mock('@/api/http', () => ({ http: { get } }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast: { error, success: vi.fn(), info: vi.fn() } }) }))
vi.mock('vue-router', () => ({ useRouter: () => ({ push: vi.fn() }) }))
vi.mock('@/components/ui/BaseModal.vue', () => ({
  default: { inheritAttrs: false, props: ['open'], template: '<div v-if="open" data-testid="modal"><slot /></div>' },
}))

const settle = () => new Promise((resolve) => setImmediate(resolve))
let app: ReturnType<typeof renderer.createApp> | undefined

async function mountCalendar() {
  vi.stubGlobal('Document', class {})
  vi.stubGlobal('ShadowRoot', class {})
  const { descriptor } = parse(dramaCalendarSource)
  const { bindings } = compileScript(descriptor, { id: 'drama-cal-v353' })
  const { code } = compileTemplate({
    id: 'drama-cal-v353',
    filename: 'DramaCalendar.vue',
    source: descriptor.template!.content,
    compilerOptions: {
      mode: 'function',
      hoistStatic: false,
      bindingMetadata: bindings,
      expressionPlugins: ['typescript'],
    },
  })
  const render = new Function('Vue', ts.transpile(code, { target: ts.ScriptTarget.ES2022 }))(Vue)
  app = renderer.createApp({ ...DramaCalendar, render })
  app.provide(Vue.ssrContextKey, {})
  app.use(VueQueryPlugin)
  app.mount(root)
  await settle()
  await settle()
}

function makeTask(partial: Partial<TaskItem>): TaskItem {
  return {
    id: 1,
    task_type: 'drama',
    taskname: '测试剧集',
    enabled: true,
    shareurl: 'https://pan.quark.cn/s/demo',
    savepath: '/tv/demo',
    extra: {},
    ...partial,
  } as TaskItem
}

function makeWeekDates(start: Date): Date[] {
  return Array.from({ length: 7 }, (_, i) => {
    const d = new Date(start.getFullYear(), start.getMonth(), start.getDate() + i)
    return d
  })
}

afterEach(() => {
  app?.unmount()
  app = undefined
  vi.unstubAllGlobals()
  vi.useRealTimers()
  vi.resetAllMocks()
})

describe('dramaCalendarSchedule v3.5.3 exact air_date engine', () => {
  it('parses YYYY-MM-DD strictly in local timezone and rejects invalid calendar dates', () => {
    const dt = parseDateOnly('2026-12-31')
    expect(dt).not.toBeNull()
    expect(dt!.getFullYear()).toBe(2026)
    expect(dt!.getMonth()).toBe(11)
    expect(dt!.getDate()).toBe(31)
    expect(formatYYYYMMDD(dt!)).toBe('2026-12-31')

    expect(parseDateOnly('2026-02-30')).toBeNull()
    expect(parseDateOnly('2026-13-01')).toBeNull()
    expect(parseDateOnly('')).toBeNull()
  })

  it('uses exact seasons_full air_date over coarse weekday fallback and suppresses non-airing days', () => {
    const task = makeTask({
      id: 10,
      tmdb_id: 1001,
      tmdb_media_type: 'tv',
      taskname: '星辰大海',
      extra: { runweek: [1, 2, 3, 4, 5, 6, 7] },
    })
    const detail: TMDBDetail = {
      media_type: 'tv',
      update_weekdays: [1, 3, 5],
      data: {
        id: 1001,
        name: '星辰大海',
        status: 'Returning Series',
        seasons_full: [
          {
            season_number: 1,
            episodes: [
              { season_number: 1, episode_number: 4, name: '旧集', air_date: '2026-12-28' }, // Day -1 (excluded)
              { season_number: 1, episode_number: 5, name: '破晓', air_date: '2026-12-29' }, // Day 0 (included)
              { season_number: 1, episode_number: 6, name: '启航', air_date: '2027-01-01' }, // Cross-year
              { season_number: 1, episode_number: 7, name: '余晖', air_date: '2027-01-01' }, // Same-day double drop
              { season_number: 1, episode_number: 8, name: '归来', air_date: '2027-01-04' }, // Day 6 (included)
              { season_number: 1, episode_number: 9, name: '后续', air_date: '2027-01-05' }, // Day 7 (excluded)
            ],
          },
        ],
      },
    }
    const schedules = buildDramaSchedules([task], { 1001: detail })
    const weekDates = makeWeekDates(new Date(2026, 11, 29)) // 2026-12-29 .. 2027-01-04
    const byDate = buildEntriesForDates(schedules, weekDates)

    // Excluded boundaries
    expect(byDate.has('2026-12-28')).toBe(false)
    expect(byDate.has('2027-01-05')).toBe(false)

    // Exact airing days
    const d0 = byDate.get('2026-12-29')!
    expect(d0).toHaveLength(1)
    expect(d0[0].airSource).toBe('official')
    expect(d0[0].airSourceLabel).toBe('官方排期')
    expect(d0[0].episodeInfo).toBe('S01E05')
    expect(d0[0].episodeTitle).toBe('破晓')
    expect(d0[0].episodeCountOnDay).toBe(1)

    // Cross-year double drop on 2027-01-01
    const d3 = byDate.get('2027-01-01')!
    expect(d3).toHaveLength(1)
    expect(d3[0].episodeInfo).toBe('S01E06–E07')
    expect(d3[0].episodeCountOnDay).toBe(2)
    expect(d3[0].episodes.map((e) => e.label)).toEqual(['S01E06 · 启航', 'S01E07 · 余晖'])

    // Day 6 boundary
    const d6 = byDate.get('2027-01-04')!
    expect(d6).toHaveLength(1)
    expect(d6[0].episodeInfo).toBe('S01E08')

    // Coarse fallback weekdays must NOT pollute non-airing days in this exact window
    expect(byDate.has('2026-12-30')).toBe(false)
    expect(byDate.has('2026-12-31')).toBe(false)
    expect(byDate.has('2027-01-02')).toBe(false)
    expect(byDate.has('2027-01-03')).toBe(false)
  })

  it('formats non-consecutive same-day episodes compactly', () => {
    expect(
      formatDayEpisodesLabel([
        { dateKey: '2026-12-29', seasonNumber: 1, episodeNumber: 5, episodeCode: 'S01E05', episodeTitle: '', label: 'S01E05' },
        { dateKey: '2026-12-29', seasonNumber: 1, episodeNumber: 8, episodeCode: 'S01E08', episodeTitle: '', label: 'S01E08' },
      ]),
    ).toBe('S01E05 等2集')
  })

  it('falls back to weekday cadence labeled 推测更新 when no future official air_date exists', () => {
    const task = makeTask({
      id: 20,
      tmdb_id: 2002,
      tmdb_media_type: 'tv',
      taskname: '长歌行',
      extra: { runweek: [2] }, // Tuesday
    })
    const detail: TMDBDetail = {
      media_type: 'tv',
      update_weekdays: [2], // Tuesday
      data: {
        id: 2002,
        name: '长歌行',
        status: 'Returning Series',
        seasons_full: [
          {
            season_number: 1,
            episodes: [
              { season_number: 1, episode_number: 1, name: '旧章', air_date: '2026-12-01' },
            ],
          },
        ],
      },
    }
    const schedules = buildDramaSchedules([task], { 2002: detail })
    const weekDates = makeWeekDates(new Date(2026, 11, 28)) // Mon Dec 28 .. Sun Jan 3
    const byDate = buildEntriesForDates(schedules, weekDates)
    const tue = byDate.get('2026-12-29')!
    expect(tue).toHaveLength(1)
    expect(tue[0].airSource).toBe('estimated')
    expect(tue[0].airSourceLabel).toBe('推测更新')
  })

  it('does not hallucinate future 推测更新 entries for ended shows with seasons_full', () => {
    const task = makeTask({
      id: 30,
      tmdb_id: 3003,
      tmdb_media_type: 'tv',
      taskname: '已完结剧',
      extra: { runweek: [1, 2, 3] },
    })
    const detail: TMDBDetail = {
      media_type: 'tv',
      update_weekdays: [1, 2, 3],
      data: {
        id: 3003,
        name: '已完结剧',
        status: 'Ended',
        seasons_full: [
          {
            season_number: 1,
            episodes: [
              { season_number: 1, episode_number: 12, name: '大结局', air_date: '2026-11-01' },
            ],
          },
        ],
      },
    }
    const schedules = buildDramaSchedules([task], { 3003: detail })
    const futureWeek = makeWeekDates(new Date(2026, 11, 28))
    expect(buildEntriesForDates(schedules, futureWeek).size).toBe(0)
  })

  it('deduplicates rescheduled episode when next_episode_to_air or last_episode_to_air overrides stale seasons_full date', () => {
    const task = makeTask({
      id: 40,
      tmdb_id: 4004,
      tmdb_media_type: 'tv',
      taskname: '改档剧',
    })
    const detail: TMDBDetail = {
      media_type: 'tv',
      data: {
        id: 4004,
        name: '改档剧',
        status: 'Returning Series',
        seasons_full: [
          {
            season_number: 1,
            episodes: [
              { season_number: 1, episode_number: 2, name: '前章', air_date: '2026-12-21' },
              { season_number: 1, episode_number: 3, name: '重逢', air_date: '2026-12-23' },
            ],
          },
        ],
        last_episode_to_air: { season_number: 1, episode_number: 2, name: '', air_date: '2026-12-22' },
        next_episode_to_air: { season_number: 1, episode_number: 3, name: '', air_date: '2026-12-24' },
      },
    }
    const schedules = buildDramaSchedules([task], { 4004: detail })
    const weekDates = makeWeekDates(new Date(2026, 11, 21)) // 2026-12-21 .. 2026-12-27
    const byDate = buildEntriesForDates(schedules, weekDates)

    // Stale dates must not appear
    expect(byDate.has('2026-12-21')).toBe(false)
    expect(byDate.has('2026-12-23')).toBe(false)

    // Rescheduled dates appear once with preserved non-empty titles
    const d22 = byDate.get('2026-12-22')!
    expect(d22).toHaveLength(1)
    expect(d22[0].episodeInfo).toBe('S01E02')
    expect(d22[0].episodeTitle).toBe('前章')
    expect(d22[0].episodeCountOnDay).toBe(1)

    const d24 = byDate.get('2026-12-24')!
    expect(d24).toHaveLength(1)
    expect(d24[0].episodeInfo).toBe('S01E03')
    expect(d24[0].episodeTitle).toBe('重逢')
    expect(d24[0].episodeCountOnDay).toBe(1)

    // Total episodes across the week must count S01E02 and S01E03 once each (total 2)
    let weekTotal = 0
    for (const d of weekDates) {
      for (const entry of byDate.get(formatYYYYMMDD(d)) || []) {
        weekTotal += entry.episodeCountOnDay || 1
      }
    }
    expect(weekTotal).toBe(2)
  })
})

describe('DramaCalendar.vue v3.5.3 rendering and jargon hygiene', () => {
  it('renders weekTotalCount without double-counting a rescheduled episode', async () => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date(2026, 11, 22, 10)) // Tue 2026-12-22

    const rescheduledTask = makeTask({
      id: 41,
      tmdb_id: 4005,
      tmdb_media_type: 'tv',
      taskname: '调档测试剧',
    })

    get.mockImplementation(async (url: string) => {
      if (url === '/tasks') return { data: [rescheduledTask] }
      if (url === '/media/tv/4005') {
        return {
          data: {
            media_type: 'tv',
            data: {
              id: 4005,
              name: '调档测试剧',
              status: 'Returning Series',
              seasons_full: [
                {
                  season_number: 1,
                  episodes: [
                    { season_number: 1, episode_number: 3, name: '改档集', air_date: '2026-12-23' },
                  ],
                },
              ],
              next_episode_to_air: { season_number: 1, episode_number: 3, name: '改档集', air_date: '2026-12-24' },
            },
          },
        }
      }
      return { data: [] }
    })

    await mountCalendar()
    expect(root.content).toContain('本周 1 集')
    expect(root.content).toContain('S01E03')
  })

  it('renders 官方排期 and 推测更新 badges, exact episode titles in modal, and zero programmer jargon', async () => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date(2026, 11, 29, 10)) // Tue 2026-12-29

    const officialTask = makeTask({
      id: 1,
      tmdb_id: 101,
      tmdb_media_type: 'tv',
      taskname: '官方剧',
      extra: { runweek: [1, 2, 3, 4, 5] },
    })
    const fallbackTask = makeTask({
      id: 2,
      tmdb_id: null,
      tmdb_media_type: null,
      taskname: '推测剧',
      extra: { runweek: [2] }, // Tuesday
    })

    get.mockImplementation(async (url: string) => {
      if (url === '/tasks') return { data: [officialTask, fallbackTask] }
      if (url === '/media/tv/101') {
        return {
          data: {
            media_type: 'tv',
            update_weekdays: [1, 2, 3],
            data: {
              id: 101,
              name: '官方剧',
              status: 'Returning Series',
              seasons_full: [
                {
                  season_number: 2,
                  episodes: [
                    { season_number: 2, episode_number: 3, name: '云开雾散', air_date: '2026-12-29' },
                    { season_number: 2, episode_number: 4, name: '风起云涌', air_date: '2026-12-29' },
                  ],
                },
              ],
            },
          },
        }
      }
      return { data: [] }
    })

    await mountCalendar()
    expect(root.content).toContain('今日 2 部')
    expect(root.content).toContain('本周 3 集')
    expect(root.content).toContain('S02E03–E04')
    expect(root.content).toContain('官方排期')
    expect(root.content).toContain('推测更新')
    expect(root.content).not.toMatch(/seasons_full|air_date|TMDB JSON/)

    const btn = root.all().find((n) => n.tag === 'button' && String(n.props.title || '').includes('官方剧'))
    expect(btn).toBeDefined()
    btn!.props.onClick({ stopPropagation() {} })
    await settle()
    expect(root.content).toContain('S02E03 · 云开雾散')
    expect(root.content).toContain('S02E04 · 风起云涌')
  })
})
