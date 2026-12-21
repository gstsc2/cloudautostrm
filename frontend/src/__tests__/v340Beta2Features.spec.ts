import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createSSRApp, h, nextTick, ref, ssrContextKey, type Component } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { renderer, root } from '@/components/business/settings/dl302/__tests__/workbenchHost'
import { NOTIFY_READ, NOTIFY_WRITE, TASK_WRITE } from '@/constants/permissions'
import { episodeOrder } from '@/api/tmdb'
import LibraryHealthSection from '@/components/business/mediaTargets/LibraryHealthSection.vue'
import { useCreateTaskForm } from '@/components/business/drama/createTask/useCreateTaskForm'
import { TmdbEpisodeGroupSelect } from '@/components/business/drama/createTask/TmdbAndNamingSection.vue'
import OrganizeTasksSection from '@/components/business/monitor/OrganizeTasksSection.vue'
import IdentifyOverrideDrawer from '@/components/business/monitor/IdentifyOverrideDrawer.vue'
import ManualOrganizeDrawer from '@/components/business/organize/ManualOrganizeDrawer.vue'
import NotificationsSection from '@/components/business/settings/NotificationsSection.vue'
import EdgePanel from '@/components/business/settings/dl302/Dl302EdgeGatewayPanel.vue'
import FleetCards from '@/components/business/settings/dl302/EdgeFleetDashboardCards.vue'

const { auth, http, toast } = vi.hoisted(() => ({
  auth: { permissions: [] as string[] },
  http: { get: vi.fn(), put: vi.fn(), post: vi.fn(), patch: vi.fn() },
  toast: { success: vi.fn(), info: vi.fn(), error: vi.fn() },
}))
vi.mock('@/api/http', () => ({ http }))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => auth }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast }) }))
vi.mock('vue-router', async original => ({
  ...await original<typeof import('vue-router')>(), useRouter: () => ({}), onBeforeRouteLeave: vi.fn(),
}))
vi.mock('@/hooks/queries/extensions', () => ({
  usePluginsQuery: () => ({ data: ref([]) }),
  useDriveAccountsQuery: () => ({ data: { value: [] } }),
  useNotificationsQuery: () => ({ data: { value: { config: {} } } }),
}))
vi.mock('@/hooks/queries/sync', () => ({ useSyncTasksQuery: () => ({ data: ref([]) }) }))
vi.mock('@/hooks/queries/tasks', () => ({ useMagicRegexQuery: () => ({ data: ref({}) }) }))
vi.mock('@/hooks/mutations/tasks', () => ({
  useCreateTaskMutation: () => ({}),
  useUpdateTaskMutation: () => ({ mutateAsync: http.patch }),
  useActivateTaskShareUrlMutation: () => ({}),
  useCheckTaskShareUrlsMutation: () => ({}),
}))
vi.mock('@/hooks/queries/settings', () => ({ useNamingCenterAdvancedQuery: () => ({ data: { value: {} } }) }))
vi.mock('@/composables/useLicensePolicy', () => ({ useLicensePolicy: () => ({ status: ref(null), isPro: ref(false) }) }))
vi.mock('@tanstack/vue-query', async original => ({
  ...await original<typeof import('@tanstack/vue-query')>(), useQuery: () => ({ data: ref(null), refetch: vi.fn() }),
}))
vi.mock('@/hooks/mutations/notifications', () => ({
  useUpdateNotificationConfigMutation: () => ({ isPending: { value: false } }),
  useTestNotificationMutation: () => ({}),
}))

let app: ReturnType<typeof renderer.createApp> | undefined
const settle = async () => {
  await new Promise(resolve => setImmediate(resolve))
  await nextTick()
}

// Vitest compiles these SFCs for SSR. Exercise their real setup and lifecycle on the Vue host.
async function mount(component: Component, props = {}) {
  app = renderer.createApp({ ...component, render: () => null }, props)
  app.provide(ssrContextKey, {})
  const state = app.mount(root).$.setupState
  await settle()
  return state
}

function unmount() {
  app?.unmount()
  app = undefined
}

beforeEach(() => {
  auth.permissions = [TASK_WRITE]
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval', 'setTimeout', 'clearTimeout'] })
})
afterEach(() => {
  unmount()
  vi.useRealTimers()
  vi.resetAllMocks()
})

describe('MediaInfo jobs', () => {
  const job = { job_id: 'job/1', status: 'queued', accepted: true, ok: true }
  it.each([
    ['completed', 'success'], ['partial', 'info'], ['failed', 'error'], ['cancelled', 'info'],
  ])('polls a 202 until %s, then stops', async (status, level) => {
    http.get.mockResolvedValueOnce({ data: {} })
      .mockResolvedValueOnce({ data: { ...job, status: 'running', progress_pct: 40 } })
      .mockResolvedValueOnce({ data: { ...job, status, result: { ok: true, message: '结果' } } })
    http.post.mockResolvedValue({ status: 202, data: job })
    const state = await mount(LibraryHealthSection)
    await state.handleSyncMediainfo()
    await settle()
    expect(http.post).toHaveBeenCalledWith('/library-health/sync-mediainfo', expect.objectContaining({
      async_job: true, use_sha1_cache: true, use_emby_sync: true,
    }), expect.objectContaining({ signal: expect.any(AbortSignal) }))
    expect(state.progress).toBe(40)
    await vi.advanceTimersByTimeAsync(10000)
    expect(state.job.status).toBe(status)
    expect(state.busy).toBe(false)
    expect(toast[level]).toHaveBeenCalledOnce()
    expect(http.get).toHaveBeenCalledTimes(3)
  })

  it('resumes the active job and ignores its stale response after cancellation', async () => {
    let finish!: (res: unknown) => void
    http.get.mockResolvedValueOnce({ data: { active_mediainfo_job_id: job.job_id } })
      .mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    http.post.mockResolvedValue({ data: { status: 'cancelled' } })
    const state = await mount(LibraryHealthSection)
    const [path, { signal }] = http.get.mock.calls[1]
    expect(path).toBe('/library-health/mediainfo-jobs/job%2F1')
    state.cancelJob()
    expect(signal.aborted).toBe(true)
    expect(http.post).toHaveBeenCalledWith(path + '/cancel', null, expect.anything())
    finish({ data: { ...job, status: 'completed' } })
    await settle()
    expect(state.job.status).toBe('cancelled')
    expect(toast.success).not.toHaveBeenCalled()
  })

  it('attaches to a conflicting job and aborts polling on unmount', async () => {
    http.get.mockResolvedValueOnce({ data: {} }).mockResolvedValue({ data: job })
    http.post.mockRejectedValue({ response: { status: 409, data: { job_id: job.job_id } } })
    const state = await mount(LibraryHealthSection)
    await state.handleSyncMediainfo()
    await settle()
    expect(state.busy).toBe(true)
    unmount()
    expect(http.get.mock.calls[1][1].signal.aborted).toBe(true)
    await vi.advanceTimersByTimeAsync(5000)
    expect(http.get).toHaveBeenCalledTimes(2)
  })

  it('discards masked credentials and clears tokens when the service origin changes', async () => {
    http.get.mockResolvedValueOnce({ data: {} }).mockResolvedValueOnce({ data: {
      enabled: true, provider_mode: 'custom_only', custom_ff_base_url: 'https://one.example',
      custom_ff_api_token: '***', batch_size: 100, timeout_sec: 10, official_pro_enabled: false,
    } })
    http.put.mockResolvedValue({ data: {} })
    const state = await mount(LibraryHealthSection)
    await state.openCacheConfig()
    expect(state.cacheDraft.custom_ff_api_token).toBeUndefined()
    state.cacheToken = 'old-secret'
    state.cacheDraft.custom_ff_base_url = 'https://two.example'
    await state.saveCacheConfig()
    expect(http.put).toHaveBeenCalledWith('/library-health/mediainfo-cache-config',
      expect.objectContaining({ custom_ff_api_token: '' }), expect.anything())
  })
})

describe('TMDB episode order', () => {
  const custom = episodeOrder({ episode_order_mode: 'episode_group', tmdb_episode_group_id: 'abc' })

  it('restores a drama task and forwards the same order to preview, run and edit', async () => {
    const emit = vi.fn()
    http.get.mockResolvedValue({ data: {} })
    const ctx = await mount({
      setup: () => useCreateTaskForm({ open: true, editTask: {
        id: 8, tmdb_id: 9, tmdb_media_type: 'tv', taskname: '剧集', savepath: '/test',
        extra: { runweek_mode: 'manual' }, ...custom,
      } }, emit),
    })
    expect(ctx.sharePreviewContext).toMatchObject(custom)
    ctx.handleRunOnce()
    expect(emit).toHaveBeenCalledWith('run-once', expect.objectContaining(custom))
    ctx.state.tmdb_id = 10
    expect(ctx.sharePreviewContext).toMatchObject(episodeOrder())
    ctx.state.episodeOrder = custom
    ctx.sourceMode = 'auto'
    await ctx.handleSubmit()
    expect(http.patch).toHaveBeenCalledWith({ taskId: 8, payload: expect.objectContaining(custom) })
  })

  it('persists a separate group for one series while retaining the task order', async () => {
    http.get.mockResolvedValue({ data: [] })
    http.post.mockResolvedValue({ data: { id: 2 } })
    const state = await mount(OrganizeTasksSection)
    state.openCreateWithPreset({ source_type: 'local', dir_path: '/test', name: '剧集' })
    state.taskDialog.form.media_type = 'tv'
    state.groupLookupId = '33'
    state.toggleWorkOrder()
    state.selectedOrder = custom
    state.groupLookupId = '34'
    expect(state.selectedOrder.episode_order_mode).toBe('aired')
    state.selectedOrder = episodeOrder({ episode_order_mode: 'absolute' })
    state.groupLookupId = '33'
    expect(state.selectedOrder).toEqual(custom)
    await state.submitTask()
    expect(http.post).toHaveBeenCalledWith('/monitor-organize/tasks', expect.objectContaining({
      episode_order_mode: 'absolute', tmdb_episode_group_id: null,
      work_episode_groups_json: JSON.stringify({ 33: { mode: 'episode_group', group_id: 'abc' } }),
    }), expect.anything())
  })

  it('resets previous bindings on manual rematch and saves the selected group', async () => {
    http.get.mockResolvedValue({ data: {} })
    http.post.mockResolvedValue({ data: {} })
    const state = await mount(IdentifyOverrideDrawer, {
      open: true, item: { id: 7, title: '作品', media_type: 'tv', tmdb_id: 42 }, initialOrder: custom,
    })
    expect(state.form.episodeOrder).toEqual(custom)
    state.form.tmdb_id = 43
    expect(state.form.episodeOrder).toEqual(episodeOrder())
    state.form.episodeOrder = custom
    await state.handleSave()
    expect(http.post).toHaveBeenCalledWith('/monitor-organize/items/7/identify-override',
      expect.objectContaining({ ...custom, tmdb_id: 43 }), expect.anything())
  })

  it('keeps the manual preview and apply payloads aligned and invalidates outdated previews', async () => {
    const state = await mount(ManualOrganizeDrawer, { open: true, context: {
      storage_kind: 'local', items: [{ path: '/test' }], media_type: 'tv', tmdb_id: 42, ...custom,
    } })
    expect(state.buildPayload(false)).toMatchObject(custom)
    expect(state.buildPayload(true)).toMatchObject(custom)
    state.previewResult = { items: [] }
    state.form.media_type = 'movie'
    await nextTick()
    expect(state.previewResult).toBeNull()
    expect(state.buildPayload()).toMatchObject(episodeOrder())
  })

  it('rejects stale series and season results, previews DVD order and clears explicit IDs', async () => {
    const id = ref(1)
    const model = ref(episodeOrder())
    const pending = new Map<string, (data: unknown) => void>()
    http.get.mockImplementation(path => new Promise(resolve => pending.set(path, data => resolve({ data }))))
    app = renderer.createApp({
      render: () => h(TmdbEpisodeGroupSelect, {
        tmdbId: id.value, modelValue: model.value, 'onUpdate:modelValue': v => { model.value = v },
      }),
    })
    app.mount(root)
    id.value = 2
    await nextTick()
    expect(http.get.mock.calls[0][1].signal.aborted).toBe(true)
    const group = { type: 3, id: 'dvd-id', name: '套装', episode_count: 25, group_count: 2 }
    pending.get('/tmdb/tv/2/episode-groups')!({ groups: [group, { ...group, id: 'arc', type: 5 }] })
    pending.get('/tmdb/tv/1/episode-groups')!({ groups: [{ ...group, name: '过期' }] })
    await settle()
    expect(root.content).not.toContain('过期')
    expect(root.content).toContain('[DVD 顺序] 套装 · 共 2 组 25 集')
    const select = root.all().find(el => el.tag === 'select')!
    select.props.onChange({ target: { value: 'arc' } })
    await nextTick()
    expect(model.value).toEqual({ episode_order_mode: 'episode_group', tmdb_episode_group_id: 'arc' })
    select.props.onChange({ target: { value: 'dvd' } })
    await nextTick()
    expect(http.get.mock.calls[2][1].signal.aborted).toBe(true)
    pending.get('/tmdb/episode-groups/dvd-id')!({ seasons: [{ season_number: 1, episode_count: 12 }, { season_number: 2, episode_count: 13 }] })
    pending.get('/tmdb/episode-groups/arc')!({ seasons: [] })
    await settle()
    expect(root.content).toContain('S01(12集) · S02(13集)')
    expect(model.value).toEqual({ episode_order_mode: 'dvd', tmdb_episode_group_id: null })
    select.props.onChange({ target: { value: 'absolute' } })
    expect(model.value.episode_order_mode).toBe('absolute')
    unmount()
    expect(http.get.mock.calls[3][1].signal.aborted).toBe(true)
  })
})

describe('risk alerts', () => {
  it.each([false, true])('validates thresholds and enforces write access (%s)', async writable => {
    auth.permissions = writable ? [NOTIFY_READ, NOTIFY_WRITE] : [NOTIFY_READ]
    const cfg = {
      enabled: true, bypass_quiet_hours_for_critical: false, cooldown_seconds: 1800,
      ip_conflict_window_seconds: 300, ip_conflict_threshold: 3,
      surge_window_seconds: 600, surge_threshold: 5,
      failure_window_seconds: 300, failure_min_samples: 10, failure_rate_pct: 35,
    }
    const path = '/notifications/risk-alerts-config'
    http.get.mockImplementation(async url => ({ data: url === path ? { ...cfg } : {} }))
    http.put.mockImplementation(async (_, data) => ({ data }))
    const state = await mount(NotificationsSection, { mode: 'channels' })
    expect(state.riskConfig).toEqual(cfg)
    state.riskConfig.failure_rate_pct = 101
    await state.saveRiskConfig()
    expect(http.put).not.toHaveBeenCalled()
    state.riskConfig.failure_rate_pct = 40
    await state.saveRiskConfig()
    if (writable) expect(http.put).toHaveBeenCalledWith(path, { ...cfg, failure_rate_pct: 40 }, expect.anything())
    else expect(http.put).not.toHaveBeenCalled()
  })
})

describe('edge dashboard', () => {
  it('serializes 15s polls and aborts a slow request on unmount', async () => {
    const path = '/dl2/edge/dashboard'
    let resolve!: (result: unknown) => void
    http.get.mockImplementation(url => url === path ? new Promise(done => { resolve = done }) : Promise.resolve({ data: [] }))
    const state = await mount(EdgePanel)
    await vi.dynamicImportSettled()
    const polls = () => http.get.mock.calls.filter(([url]) => url === path)
    await vi.advanceTimersByTimeAsync(30000)
    expect(polls()).toHaveLength(1)
    resolve({ data: { nodes: [] } })
    await settle()
    await vi.advanceTimersByTimeAsync(15000)
    await vi.dynamicImportSettled()
    expect(polls()).toHaveLength(2)
    unmount()
    expect(polls()[1][1].signal.aborted).toBe(true)
    resolve({ data: { nodes: [{ node_id: 'late' }] } })
    await settle()
    expect(state.dashboard.nodes).toEqual([])
  })

  it('drains proxy traffic by changing only the node scope', async () => {
    const node = { node_id: 'edge-a', name: 'A', scope: 'stream_headers' }
    http.get.mockResolvedValue({ data: { nodes: [node] } })
    http.patch.mockResolvedValue({ data: { ...node, scope: 'redirect_only' } })
    const state = await mount(EdgePanel)
    await vi.dynamicImportSettled()
    await state.redirectOnly(state.dashboard.nodes[0])
    expect(http.patch).toHaveBeenCalledWith('/dl2/edge/nodes/edge-a', { scope: 'redirect_only' }, expect.anything())
    expect(state.nodes[0].scope).toBe('redirect_only')
  })

  it('renders threshold boundaries, caps the bar, and hides write actions', async () => {
    const dashboard = {
      fleet_summary: { active_302_sessions_total: 3, active_proxy_sessions_total: 1, global_proxy_budget: {} },
      nodes: [59, 60, 79, 80, 120].map(pct => ({
        name: '节点', node_id: String(pct), scope: 'stream_headers', online_status: 'online',
        allocated_quota: { max_mbps: 25 }, live_metrics: { bandwidth_utilization_pct: pct, l1_hit_rate: 0.91 },
      })),
    }
    const html = await renderToString(createSSRApp(FleetCards, { dashboard, canWrite: false, pending: {} }))
    expect(html).toContain('直连占比 75%')
    expect(html.match(/bg-emerald-500/g)).toHaveLength(1)
    expect(html.split('bg-[#E5B869]')).toHaveLength(3)
    expect(html.match(/小带宽接近满载/g)).toHaveLength(2)
    expect(html).toContain('width:100%')
    expect(html).not.toContain('排空中转')
    expect(html).not.toContain('overflow-hidden')
  })
})
