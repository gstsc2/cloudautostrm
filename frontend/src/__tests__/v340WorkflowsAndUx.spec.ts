import fs from 'node:fs'
import path from 'node:path'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { createSSRApp, nextTick, ssrContextKey, type Component } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { renderer, root } from '@/components/business/settings/dl302/__tests__/workbenchHost'
import { TASK_READ, TASK_WRITE, TASK_RUN, NOTIFY_READ, NOTIFY_WRITE } from '@/constants/permissions'
import { APP_NAV_ITEMS } from '@/constants/navigation'
import { filterQuickCommands } from '@/constants/quickCommands'
import { appRoutes } from '@/router/routes'
import { http } from '@/api/http'
import { cancelWorkflowRun, createWorkflowFromPreset, runWorkflow, toggleWorkflow } from '@/api/workflows'
import WorkflowsPage from '@/pages/WorkflowsPage.vue'
import WorkflowCanvas, { stepNames } from '@/components/business/workflows/WorkflowCanvas.vue'
import WorkflowStepModal from '@/components/business/workflows/WorkflowStepModal.vue'
import RuntimeMemoryProfileCard from '@/components/business/settings/system/RuntimeMemoryProfileCard.vue'
import NotificationsSection from '@/components/business/settings/NotificationsSection.vue'
import TelegramPage from '@/pages/TelegramPage.vue'
import Header from '@/components/layout/Header.vue'

const { auth, toast, mutate, version, notification } = vi.hoisted(() => ({
  auth: { permissions: [] as string[] },
  toast: { info: vi.fn(), success: vi.fn(), error: vi.fn() },
  mutate: vi.fn(), version: vi.fn(),
  notification: { value: { config: { __channel_event_routes: { bark: ['health'] } } } },
}))
vi.mock('@/api/http', () => ({ http: { get: vi.fn(), patch: vi.fn(), put: vi.fn(), post: vi.fn() } }))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => auth }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast }) }))
vi.mock('@/composables/useTheme', () => ({ useTheme: () => ({}) }))
vi.mock('@/composables/useOnboarding', () => ({ useOnboarding: () => ({}) }))
vi.mock('@/api/health', () => ({ checkLatestVersion: version, getHealth: async () => ({}) }))
vi.mock('@/hooks/queries/tasks', () => ({ useTasksQuery: () => ({}) }))
vi.mock('@/hooks/queries/extensions', () => ({ useNotificationsQuery: () => ({ data: notification }) }))
vi.mock('@/hooks/mutations/notifications', () => ({
  useUpdateNotificationConfigMutation: () => ({ mutateAsync: mutate, isPending: { value: false } }),
  useTestNotificationMutation: () => ({}),
}))
vi.mock('vue-router', async importOriginal => ({
  ...await importOriginal<typeof import('vue-router')>(),
  useRouter: () => ({}), useRoute: () => ({ path: '/', query: { tab: 'monitor' } }), onBeforeRouteLeave: vi.fn(),
}))

let app: ReturnType<typeof renderer.createApp> | undefined
async function settle() {
  await new Promise(resolve => setImmediate(resolve))
  await nextTick()
}
// The Node suite compiles SFCs for SSR. Run mounted hooks in the shared Vue
// test host, then render the resulting state with the real SSR template.
async function mount(component: Component, props = {}) {
  app = renderer.createApp({ ...component, render: () => null }, props)
  app.provide(ssrContextKey, {})
  const vm = app.mount(root)
  await settle()
  const state = vm.$.setupState
  const html = () => renderToString(createSSRApp({ ...component, setup: () => state }, props))
  return { state, html }
}
afterEach(() => {
  app?.unmount()
  app = undefined
  auth.permissions = []
  vi.unstubAllGlobals()
  vi.useRealTimers()
  vi.resetAllMocks()
})

const steps = [
  { id: 's1', name: '扫描影片', enabled: true, type: 'library_health_scan', config: {}, on_error: 'abort' },
  { id: 's2', name: '通知管理员', enabled: true, type: 'notify_dispatch', config: {}, on_error: 'continue' },
]
const flow = { id: 6, enabled: true, name: '巡检', trigger_type: 'manual', trigger_config: {}, steps }

describe('v3.4 工作流', () => {
  it('registers the real page, organize group tail and permission-aware search', () => {
    expect(appRoutes[0].children?.find(r => r.path === 'workflows')).toMatchObject({
      component: expect.any(Function), meta: { permission: TASK_READ },
    })
    expect(APP_NAV_ITEMS.find(item => item.id === 'group-organize')?.children?.at(-1)?.path).toBe('/workflows')
    expect(filterQuickCommands('工作流', [TASK_READ]).map(item => item.to)).toContain('/workflows')
    expect(filterQuickCommands('工作流', [])).toEqual([])
  })

  it('uses preset, toggle, run and cancel contracts', async () => {
    vi.mocked(http.post).mockResolvedValue({ data: {} })
    vi.mocked(http.patch).mockResolvedValue({ data: {} })
    await createWorkflowFromPreset('tg_to_emby')
    await toggleWorkflow(6, false)
    await runWorkflow(6)
    await cancelWorkflowRun(9)
    expect(http.post).toHaveBeenCalledWith('/workflows/from-preset', { preset_key: 'tg_to_emby', enabled: true })
    expect(http.patch).toHaveBeenCalledWith('/workflows/6/toggle', { enabled: false })
    expect(http.post).toHaveBeenCalledWith('/workflows/6/run')
    expect(http.post).toHaveBeenCalledWith('/workflows/runs/9/cancel')
  })

  it('moves, disables and removes without mutating the original steps', async () => {
    const onChange = vi.fn()
    const { state, html } = await mount(WorkflowCanvas, { flow, results: [], locked: false, onChange })
    expect(await html()).toContain('在第 2 步前插入')
    state.change(0, 1)
    expect(onChange).toHaveBeenLastCalledWith([steps[1], steps[0]])
    state.change(0, 'toggle')
    expect(onChange).toHaveBeenLastCalledWith([{ ...steps[0], enabled: false }, steps[1]])
    state.change(0, 'delete')
    expect(onChange).toHaveBeenLastCalledWith([steps[1]])
    expect(steps[0].enabled).toBe(true)
  })

  it('enforces the twelve-step limit and exposes eighteen step types', async () => {
    expect(Object.keys(stepNames)).toHaveLength(18)
    const { html } = await mount(WorkflowCanvas, { flow: { ...flow, steps: Array.from({ length: 12 }, (_, id) => ({ ...steps[0], id })) }, results: [], locked: false })
    expect(await html()).not.toMatch(/添加动作|添加步骤|步前插入/)
  })

  it('applies the weekly shortcut with timezone through the modal', async () => {
    const onTrigger = vi.fn()
    const { state } = await mount(WorkflowStepModal, { trigger: { trigger_type: 'cron', trigger_config: {} }, stepId: '', onTrigger })
    state.cron = state.cronPresets['每周一 08:15']
    state.save()
    expect(onTrigger).toHaveBeenCalledWith({ trigger_type: 'cron', trigger_config: { cron: '15 8 * * 1', timezone: 'Asia/Shanghai' } })
  })

  it('keeps form edits local and normalizes channel lists before saving', async () => {
    const onStep = vi.fn()
    const step = { ...steps[1], config: { channels: ['bark'], event_category: 'risk_alert' } }
    const { state } = await mount(WorkflowStepModal, { step, stepId: step.id, onStep })
    state.list = 'telegram， bark'
    state.cfg.event_category = 'system'
    state.save()
    expect(onStep.mock.calls[0][0].config).toMatchObject({ channels: ['telegram', 'bark'], event_category: 'system' })
    expect(step.config).toEqual({ channels: ['bark'], event_category: 'risk_alert' })
  })

  it('ignores a delayed response after switching workflows even when the transport ignores abort', async () => {
    auth.permissions = [TASK_READ]
    let finish!: (value: unknown) => void
    const other = { ...flow, id: 7, name: '同步' }
    vi.mocked(http.get).mockResolvedValueOnce({ data: { items: [flow, other], presets: [] } })
      .mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
      .mockResolvedValueOnce({ data: [{ id: 72, status: 'success', step_results: [] }] })
    const { state, html } = await mount(WorkflowsPage)
    const signal = vi.mocked(http.get).mock.calls[1][1]!.signal
    state.select(other)
    finish({ data: [{ id: 61, status: 'running', step_results: [] }] })
    await settle()
    expect(signal?.aborted).toBe(true)
    expect(state.displayed.id).toBe(72)
    expect(await html()).not.toMatch(/保存工作流|停止执行|立即执行/)
  })

  it('工作流仅在手动刷新记录成功后提示', async () => {
    auth.permissions = [TASK_READ]
    vi.mocked(http.get).mockResolvedValueOnce({ data: { items: [flow], presets: [] } })
      .mockResolvedValue({ data: { items: [] } })
    const { state } = await mount(WorkflowsPage)
    expect(toast.success).not.toHaveBeenCalled()
    await state.refreshRuns(undefined, true)
    vi.mocked(http.get).mockRejectedValueOnce(new Error('加载失败'))
    await state.refreshRuns(undefined, true)
    expect(toast.success.mock.calls).toEqual([['已刷新']])
    expect(state.historyFailed).toBe(true)
  })

  it('saves a new definition and selects the server-assigned ID', async () => {
    auth.permissions = [TASK_READ, TASK_WRITE]
    vi.mocked(http.get).mockResolvedValueOnce({ data: { items: [], presets: [] } })
      .mockResolvedValueOnce({ data: { items: [flow], presets: [] } })
      .mockResolvedValueOnce({ data: [] })
    vi.mocked(http.post).mockResolvedValueOnce({ data: flow })
    const { state } = await mount(WorkflowsPage)
    state.draft.name = ' 巡检 '
    state.editor = { kind: 'insert', index: 0 }
    state.applyStep(steps[0])
    await state.persist()
    expect(http.post).toHaveBeenCalledWith('/workflows', expect.objectContaining({ name: '巡检', steps: [steps[0]] }))
    expect(state.selectedId).toBe(6)
    expect(state.dirty).toBe(false)
  })

  it.each(['partial', 'cancelled', 'failed', 'success'])('polls only the running detail and renders %s without guessing success', async status => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    auth.permissions = [TASK_READ, TASK_WRITE, TASK_RUN]
    const run = { id: 12, status: 'running', duration_ms: 1, step_results: [{ step_id: 's1', status: 'running' }] }
    vi.mocked(http.get).mockResolvedValueOnce({ data: { items: [flow], presets: [] } })
      .mockResolvedValueOnce({ data: { items: [run] } })
      .mockResolvedValueOnce({ data: { ...run, status, step_results: [{ step_id: 's1', status, duration_ms: 42 }] } })
    const { html } = await mount(WorkflowsPage)
    expect(await html()).toContain('停止执行')
    await vi.advanceTimersByTimeAsync(1499)
    expect(http.get).toHaveBeenCalledTimes(2)
    await vi.advanceTimersByTimeAsync(1)
    expect(http.get).toHaveBeenLastCalledWith('/workflows/runs/12', expect.objectContaining({ signal: expect.any(AbortSignal) }))
    const content = await html()
    expect(content).toContain(({ partial: '部分成功', cancelled: '已取消', failed: '失败', success: '成功' })[status])
    expect(content).toContain('42 ms')
    expect(content).not.toContain('停止执行')
    const signal = vi.mocked(http.get).mock.calls.at(-1)![1]!.signal
    app!.unmount()
    app = undefined
    expect(signal?.aborted).toBe(true)
    expect(vi.getTimerCount()).toBe(0)
  })
})

describe('v3.4 设置与布局', () => {
  it('aligns all eight pages with the header and keeps the sticky policy column', () => {
    const source = (file: string) => fs.readFileSync(path.resolve(__dirname, '..', file + '.vue'), 'utf8')
    for (const name of ['Drives', 'DrivesRoutingRisk', 'Tasks', 'StrmSync', 'Settings', 'OperationLogs', 'Telegram', 'Workflows']) {
      expect(source('pages/' + name + 'Page')).toContain('max-w-[1680px]')
    }
    expect(source('components/ui/page-header/PageHeader')).toContain('max-w-[1680px]')
    const panel = source('components/business/settings/dl302/Dl302MultiAccountWorkbenchPanel')
    expect(panel).toMatch(/<Dl302WorkbenchRadarBanner[\s\S]*<Dl302WorkbenchPolicyStrip[\s\S]*<Dl302WorkbenchDriveCockpit/)
    const cockpit = source('components/business/settings/dl302/Dl302WorkbenchDriveCockpit')
    expect(cockpit).toContain('lg:grid-cols-[248px_minmax(0,1fr)]')
    expect(cockpit).toMatch(/workbench-drive-rail[\s\S]*overflow-x-auto[\s\S]*全部总览[\s\S]*workbench-drive-cards/)
    expect(panel).not.toContain('xl:col-span-7')
  })

  it('keeps an empty channel subscription distinct from all and debounces separate channels', async () => {
    auth.permissions = [NOTIFY_READ, NOTIFY_WRITE]
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const { state, html } = await mount(NotificationsSection, { mode: 'channels' })
    expect(await html()).toContain('风控告警')
    expect(state.selectedCategories('bark')).toEqual(['health'])
    state.changeCategory('bark', 'health')
    state.changeCategory('telegram', 'risk_alert')
    await vi.advanceTimersByTimeAsync(349)
    expect(mutate).not.toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(1)
    expect(mutate).toHaveBeenCalledTimes(1)
    const routes = mutate.mock.calls[0][0].__channel_event_routes
    expect(routes.bark).toEqual([])
    expect(routes.telegram).toHaveLength(6)
    expect(routes.telegram).not.toContain('risk_alert')
    state.changeCategory('bark')
    await vi.advanceTimersByTimeAsync(350)
    expect(mutate.mock.calls[1][0].__channel_event_routes).toEqual({ telegram: routes.telegram })
  })

  it('does not include unsaved credentials in an automatic category update', async () => {
    auth.permissions = [NOTIFY_READ, NOTIFY_WRITE]
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const { state } = await mount(NotificationsSection, { mode: 'channels' })
    state.openChannelEditor('telegram')
    state.setFieldValue('TG_BOT_TOKEN', 'unfinished')
    state.changeCategory('telegram', 'health')
    await vi.advanceTimersByTimeAsync(350)
    expect(mutate.mock.calls[0][0]).not.toHaveProperty('TG_BOT_TOKEN')
    expect(state.getFieldValue('TG_BOT_TOKEN')).toBe('unfinished')
  })

  it('prevents read-only changes to notification routing', async () => {
    auth.permissions = [NOTIFY_READ]
    const { state } = await mount(NotificationsSection, { mode: 'channels' })
    expect(state.routesDisabled).toBe(true)
    state.changeCategory('bark', 'health')
    expect(state.selectedCategories('bark')).toEqual(['health'])
  })

  it('refreshes the effective memory tier and RSS after a mode change', async () => {
    auth.permissions = [TASK_READ, TASK_WRITE]
    const profile = {
      mode: 'auto', resolved_tier: 'balanced', memory_limit_source: 'cgroup_v2', memory_limit_bytes: 4 * 1024 ** 3,
      process_rss_bytes: 208 * 1024 ** 2, memory_usage_pct: 46.2, db_driver: 'sqlite3', effective_cache_kib_per_conn: 4096,
    }
    vi.mocked(http.get).mockResolvedValueOnce({ data: profile })
    vi.mocked(http.put).mockResolvedValueOnce({ data: {
      ...profile, mode: 'eco', resolved_tier: 'eco', effective_cache_kib_per_conn: 2048, process_rss_bytes: 200 * 1024 ** 2,
    } })
    const { state, html } = await mount(RuntimeMemoryProfileCard)
    expect(await html()).toContain('4.00 GB')
    expect(await html()).toContain('208.0 MB')
    await state.refresh('eco')
    await settle()
    expect(http.put).toHaveBeenCalledWith('/system-settings/memory-profile', { mode: 'eco' })
    expect(await html()).toContain('2 MiB/连接')
    expect(await html()).toContain('200.0 MB')
  })

  it('捕获记录显示中文来源、网盘和转存状态', async () => {
    auth.permissions = [TASK_READ, TASK_WRITE]
    vi.mocked(http.get).mockResolvedValue({ data: { items: [] } })
    const { state, html } = await mount(TelegramPage, { embedded: true })
    state.activeTab = 'captures'
    state.captures = [{ id: 1, drive_type: 'quark', source: 'user_monitor', status: 'saving', title: '山海' }]
    const content = await html()
    expect(content).toContain('账号监控')
    expect(content).toContain('[夸克] 山海')
    expect(content).toContain('转存中')
    expect(content).not.toMatch(/user_monitor|saving|quark/)
  })

  it('submits the trimmed Telegram reference once and honors the returned warning and chat list', async () => {
    auth.permissions = [TASK_READ, TASK_WRITE]
    vi.mocked(http.get).mockResolvedValue({ data: { logged_in: true, enabled: true } })
    vi.mocked(http.post).mockResolvedValue({ data: {
      monitored_chats: [{ id: '-100123456', title: '影片频道' }], warning: '仅支持手动抓取',
    } })
    const { state, html } = await mount(TelegramPage, { embedded: true })
    expect(state.canResolveChat).toBeFalsy()
    state.chatRef = ' @movies '
    await Promise.all([state.handleResolveChat(), state.handleResolveChat()])
    expect(http.post).toHaveBeenCalledTimes(1)
    expect(http.post).toHaveBeenCalledWith('/telegram/user-monitor/resolve-chat', {
      chat_ref: '@movies', auto_join: true, add_to_monitor: true,
    })
    expect(toast.info).toHaveBeenCalledWith('仅支持手动抓取')
    expect(await html()).toContain('影片频道')
    expect(state.chatRef).toBe('')
  })

  it.each([true, false])('shows the avatar dot and release shortcut only for has_update=%s', async has_update => {
    vi.stubGlobal('window', new EventTarget())
    vi.stubGlobal('document', new EventTarget())
    version.mockResolvedValue({ has_update, latest_version: 'v3.4', release_url: 'https://example.org/release' })
    const { state, html } = await mount(Header)
    const content = await html()
    expect(content.includes('bg-rose-500 ring-2')).toBe(has_update)
    expect(content.includes('有新版本')).toBe(has_update)
    if (has_update) {
      expect(content).toMatch(/md:inline-flex[^>]*>\s*有新版本/)
      state.toggleUserMenu()
      expect(await html()).toContain('查看新版本 v3.4')
    }
  })
})
