import { describe, expect, it, vi } from 'vitest'
import { createSSRApp } from 'vue'
import { renderToString } from 'vue/server-renderer'
import TaskCard from '@/components/business/drama/TaskCard.vue'
import TaskListRow from '@/components/business/drama/TaskListRow.vue'
import { computeDramaProgressDisplay, scheduledCheckHint } from '@/components/business/drama/dramaProgressDisplay'
import type { DramaProgressEvidence, TaskItem } from '@/types/tasks'

vi.mock('@/api/tasks', () => ({ flushTaskPendingQualityWait: vi.fn() }))
vi.mock('@/api/opsCenter', () => ({ previewTaskTransferPlan: vi.fn(), triggerTaskAutoSearch: vi.fn() }))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ permissions: ['task:read'] }) }))
vi.mock('@tanstack/vue-query', () => ({ useQueryClient: () => ({}) }))

const task = {
  id: 7, task_uid: 'uid-a', task_type: 'drama', taskname: '山海', tmdb_id: 18, tmdb_media_type: 'tv',
  shareurl: '', savepath: '/剧集', enabled: true, extra: {},
}
const saved = {
  available: true, tmdb_season: 1, tmdb_episode: 10, saved_season: 1, saved_episode: 10,
  is_latest: true, behind_episodes: 0, missing_episodes: [],
}
const stale = {
  saved_episodes: 0, total_episodes: 10, saved_episode_numbers: [], missing_episodes: [9, 10],
  savepath_empty_state: 'never_transferred', reason: 'slot_v2 anchor_fid',
} as const

it.each([
  [{ pending_initial_search: true }, '搜源中…'],
  [{ last_search_status: 'running' }, '搜源中…'],
  [{ last_search_status: 'success' }, '已找到分享链接'],
  [{ enabled: true }, '待搜源'],
] as const)('追剧紧凑列表显示 %j 对应的搜源阶段', async (auto_search, label) => {
  const html = await renderToString(createSSRApp(TaskListRow, { task: { ...task, extra: { auto_search } } }))
  expect(html).toContain(`>${label}</span>`)
  expect(html).toContain(`title="${label}（点击查看追剧日志）"`)
  expect(html).not.toContain('>未执行</span>')
})

it('暂停任务不显示搜源中，正在搜源时仍保留最近的转存结果', async () => {
  const extra = { auto_search: { enabled: true, pending_initial_search: true } }
  const render = (enabled: boolean) => renderToString(createSSRApp(TaskListRow, { task: {
    ...task, enabled, extra, executions: [{ status: 'failed', started_at: '2026-12-16T12:30:00Z' }],
  } }))
  expect(await render(false)).not.toMatch(/搜源中…|待搜源/)
  expect(await render(true)).toMatch(/搜源中…[^]*?失败/)
})

describe.each([['卡片', TaskCard], ['列表', TaskListRow]] as const)('%s的分集记录', (_, component) => {
  const render = (fields: Partial<TaskItem>, progressInfo: object = stale) =>
    renderToString(createSSRApp(component, { task: { ...task, ...fields }, progressInfo }))

  it.each([
    [3, 16, 14, '已存 S03E16 · TMDB 最新 S03E14'],
    [1, 20261211, 18, '已存至 2026-12-11 · TMDB 最新 S01E18'],
    [2, 36, 36, '已存 S02E36（已是最新）'],
  ] as const)('分别标注已存进度与播出进度（第 %i 季）', async (season, episode, latest, expected) => {
    const html = await render({ drama_update_progress: {
      ...saved, saved_season: season, tmdb_season: season, saved_episode: episode, tmdb_episode: latest,
    } }, {})
    expect(html).toContain(expected)
    expect(html).not.toContain('→ S')
    const confirmed = await render({
      progress_evidence: { state: 'caught_up', saved_season: season, saved_episode: episode },
      drama_update_progress: { ...saved, tmdb_season: season, tmdb_episode: latest },
    }, {})
    expect(confirmed).toContain(expected)
  })

  it('已转存十集，媒体库只更新了八集，保留转存进度并标明待入库的两集', async () => {
    const hint = '已完结并追平，暂停定时检查，可手动运行'
    const html = await render({
      drama_update_progress: { ...saved, pending_import: [9, 10], library_confirmed: false },
      progress_evidence: { state: 'library_lag' }, next_scheduled_check_hint: hint,
    }, { ...stale, saved_episodes: 8, saved_episode_numbers: [1, 2, 3, 4, 5, 6, 7, 8] })
    expect(html).toContain('已转存待入库')
    expect(html).toContain('S01E10')
    expect(html).toMatch(/title="[^"]*E09–E10[^"]*无需重复转存/)
    expect(html).toContain('核对分集记录')
    expect(html).toContain(hint)
    expect(html).not.toMatch(/落后|缺集|缺 2 集|尚未转存|S01E08|slot_v2|anchor_fid/)
  })

  it.each([
    ['unknown', '进度待核验', '保留上次可信进度'],
    ['conflict', '进度待核验', '保留上次可信进度'],
    ['anchor_pending', '起始文件待确认', '已暂停自动全量转存'],
    ['library_lag', '已转存待入库', '无需重复转存'],
  ] as const)('%s 既不归零也不把旧记录当成当前缺集', async (state, label, explanation) => {
    const progress_evidence = { state, reason: 'ANCHOR_UNRESOLVED' }
    const noHistory = await render({ drama_update_progress: { available: false, progress_evidence } })
    const withHistory = await render({ drama_update_progress: saved, progress_evidence })
    for (const html of [noHistory, withHistory]) {
      expect(html).toContain(label)
      expect(html).toContain(explanation)
      expect(html).toMatch(new RegExp('title="[^"]*' + label + '[^"]*' + explanation))
      expect(html).not.toMatch(/已存 0 集|已存 0\/|尚未转存|已是最新|落后|缺集|ANCHOR_UNRESOLVED|slot_v2|anchor_fid/)
    }
    expect(noHistory).not.toMatch(/width:\s*\d+%/)
    expect(withHistory).toContain('S01E10')
    if (state !== 'library_lag') expect(withHistory).not.toMatch(/width:\s*100%/)
  })

  it('任务未关联剧集时也能看到后端提供的日程，不自行推测检查时间', async () => {
    const hint = '按今日播映日程检查'
    expect(await render({ tmdb_id: null, next_scheduled_check_hint: hint })).toContain(hint)
    expect(await render({ tmdb_is_ended: true, subscription_completed: true })).not.toMatch(/暂停定时检查|自动跳过|按今日播映/)
    expect(await render({ tmdb_media_type: 'movie' })).not.toContain('核对分集记录')
  })

  it('批量选择时不提供单任务切换入口', async () => {
    const html = await renderToString(createSSRApp(component, { task, batchMode: true }))
    expect(html).not.toContain('核对分集记录')
  })

  it('确认入库后保留进度，已确认无副本时不让旧汇总恢复进度', async () => {
    const complete = await render({ progress_evidence: { state: 'complete' }, drama_update_progress: saved })
    expect(complete).toContain('已完结')
    expect(complete).toContain('S01E10')
    expect(complete).not.toContain('尚未转存')
    const retired = await render({ progress_evidence: { state: 'retired_empty' } },
      { ...saved, saved_episodes: 10, total_episodes: 10, saved_episode_numbers: [10] })
    expect(retired).toContain('已确认无有效副本')
    expect(retired).not.toMatch(/已存：S01E10|已是最新|width:\s*100%/)
  })
})

it('进度摘要保留可信季集，优先展示本次核对出的缺集范围', () => {
  const display = (progress_evidence: DramaProgressEvidence) =>
    computeDramaProgressDisplay({ ...task, progress_evidence, drama_update_progress: { ...saved, saved_episode: null } },
      { total_episodes: 10, saved_episodes: 0, missing_episodes: [7, 8] })
  expect(display({ state: 'unknown', saved_season: 1, saved_episode: 6 })).toMatchObject({
    savedText: 'S01E06', hasBar: false, missingRangeText: '',
  })
  expect(display({ state: 'partial', saved_episode: 10, saved_season: 1, behind_episodes: 2, missing_episodes: [3, 4] }))
    .toMatchObject({ label: '缺 2 集', missingRangeText: 'E03–E04', percent: 80 })
  expect(display({ state: 'new' })?.label).toBe('尚未首次转存')
  expect(display({ state: 'caught_up', saved_episode: 10 })?.label).toBe('已追平')
})

it('不展示内部调度原因或禁止词', () => {
  for (const hint of [null, '', 'schedule_skip', '检查 slot_v2', '检查 epoch', '永久', '免费']) {
    expect(scheduledCheckHint({ next_scheduled_check_hint: hint })).toBe('')
  }
})
