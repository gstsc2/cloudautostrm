import { afterEach, expect, it, vi } from 'vitest'
import { createSSRApp, nextTick, ref, ssrContextKey, type Component } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { renderer, root } from '@/components/business/settings/dl302/__tests__/workbenchHost'
import CreateSyncSheet from '@/components/business/sync/CreateSyncSheet.vue'
import SubreqSection from '@/components/business/settings/SubreqSection.vue'
import DramaDashboard from '@/components/business/drama/DramaDashboard.vue'

const { toast, create, update, getAccounts, request, save, records, dashboard } = vi.hoisted(() => ({
  toast: { error: vi.fn(), info: vi.fn(), success: vi.fn() },
  create: vi.fn(),
  update: vi.fn(),
  getAccounts: vi.fn(),
  request: vi.fn(),
  save: vi.fn(),
  records: vi.fn(),
  dashboard: vi.fn(),
}))
const accounts = [
  { id: 1, name: '夸克', drive_type: 'quark', enabled: true },
  { id: 2, name: '天翼', drive_type: 'cloud189', enabled: true },
  { id: 3, name: '115 网盘', drive_type: '115', enabled: false },
  { id: 42, name: '光鸭云盘-2', drive_type: 'guangya', enabled: true, account_role: 'sub_player' },
]
vi.mock('@/api/http', () => ({ http: {} }))
vi.mock('vue-router', () => ({ useRouter: () => ({ push: vi.fn() }) }))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ permissions: ['drive_account:read', 'subreq:write'] }) }))
vi.mock('@/api/extensions', () => ({ fetchDriveAccounts: getAccounts }))
vi.mock('@/api/extensionsHub', () => ({
  fetchSubreqSettings: async () => ({ enabled: true }),
  fetchSubreqRequests: async () => ({ items: [], total: 0 }),
  fetchSubreqChannels: async () => ['web', 'telegram', 'webhook', 'emby'].map(channel =>
    ({ channel, enabled: true, default_account: '115 网盘' })),
  updateSubreqChannel: save,
  createSubreq: request,
}))
vi.mock('@/api/organizeHub', () => ({ fetchOrganizeRecords: records }))
vi.mock('@/composables/useHomeDashboardData', () => ({ useHomeDashboardData: dashboard }))
vi.mock('@/components/business/organize/ManualOrganizeDrawer.vue', () => ({ default: { render: () => null } }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast }) }))
vi.mock('@/hooks/queries/extensions', () => ({ useDriveAccountsQuery: () => ({ data: ref(accounts) }) }))
vi.mock('@/hooks/queries/tasks', () => ({ useTasksQuery: () => ({ data: ref([]) }) }))
vi.mock('@/hooks/mutations/sync', () => ({
  useCreateSyncTaskMutation: () => ({ mutate: create, isPending: ref(false) }),
  useUpdateSyncTaskMutation: () => ({ mutate: update, isPending: ref(false) }),
}))
vi.mock('@/components/ui/BaseModal.vue', () => ({
  default: { inheritAttrs: false, props: ['open'], setup: (p: any, { slots }: any) =>
    () => p.open ? [slots.default?.(), slots.footer?.()] : null },
}))

// Run mounted hooks in the Node host and render the real template with the resulting state.
let app: ReturnType<typeof renderer.createApp>
async function mount(component: Component, props = {}) {
  app = renderer.createApp({ ...component, render: () => null }, props)
  app.provide(ssrContextKey, {})
  const state = app.mount(root).$.setupState as Record<string, any>
  await new Promise(resolve => setImmediate(resolve))
  const html = () => renderToString(createSSRApp({ ...component, setup: () => state }, props))
  return { state, html }
}

afterEach(() => {
  app?.unmount()
  vi.clearAllMocks()
})

it('R5-P2-03 四个通道保留禁用提示，新请求不能选取或继承已禁用的账号', async () => {
  getAccounts.mockResolvedValue(accounts)
  request.mockResolvedValue({ title: '山海' })
  save.mockImplementation(async (_, data) => data)
  const { state, html } = await mount(SubreqSection)
  state.showCreateBox = true
  const output = await html()
  expect(output.match(/<option[^>]*disabled[^>]*>\s*115 网盘（已禁用，请改选其他账号）/g)).toHaveLength(4)
  expect(output.match(/<p[^>]*amber[^>]*>\s*[^<]*已禁用/g)).toHaveLength(4)
  const form = output.split('手动提交订阅请求')[1].split('提交请求')[0]
  expect(form).not.toContain('value="115 网盘"')
  expect(form).toContain('value="夸克"')
  const web = state.channelDrafts[0]
  await state.saveChannel(web)
  expect(save).not.toHaveBeenCalled()
  web.default_account = '天翼'
  state.createForm.title = '山海'
  await state.handleCreateSubmit()
  state.createForm.requested_account = '115 网盘'
  await state.handleCreateSubmit()
  expect(request).not.toHaveBeenCalled()
  await state.saveChannel(web)
  expect(save).toHaveBeenCalledOnce()
  state.createForm.requested_account = ''
  await state.handleCreateSubmit()
  expect(request).toHaveBeenCalledOnce()
})

it('R5-P2-03 没有启用的账号时显示提示并阻止提交', async () => {
  getAccounts.mockResolvedValue([accounts[2]])
  const { state, html } = await mount(SubreqSection)
  state.showCreateBox = true
  state.createForm.title = '山海'
  expect(await html()).toContain('没有可用的网盘账号')
  await state.handleCreateSubmit()
  expect(request).not.toHaveBeenCalled()
})

const started_at = '2026-12-20T02:00:00Z'
function mountActivity(items: object[], executions: object[], failures: object[], counts: object = {}) {
  records.mockResolvedValue({ items, counts: { today: 1443, ...counts } })
  dashboard.mockReturnValue({
    ensureLoaded: vi.fn(), posterUrlForTask: () => '', dramaLoading: ref(false),
    dramaTasks: ref([{ id: 1, taskname: '现在就出发', executions }]),
    dramaOverview: ref({ recent_failures: failures }),
  })
  return mount(DramaDashboard, { section: 'activity' })
}

it.each([undefined, 0, 7])('R5-P2-04 今日入库只计算成功的记录，返回值为 %s', async today_success => {
  const { html } = await mountActivity([], [], [], { today_success })
  expect(await html()).toContain(`今日入库 ${today_success ?? 0} 条`)
})

it('R5-P2-05 合并后先筛选再截取，待确认、跳过和进行中均不计为成功或异常', async () => {
  const items = Array.from({ length: 8 }, (_, i) => ({
    record_id: String(i), title: '待处理' + i, status: 'needs_confirm', created_at: '2026-12-20T04:00:00Z',
  }))
  const { state, html } = await mountActivity([
    ...items, { record_id: 's', title: '整理成功', status: 'success' },
    { record_id: 'f', title: '整理失败', status: 'failed' },
    { record_id: 'x', title: '重复整理', status: 'skipped' },
  ], [
    { id: 1, status: 'skipped', started_at }, { id: 2, status: 'running', started_at },
    { id: 3, status: 'success', started_at }, { id: 4, status: 'failed', started_at, message: '转存失败' },
  ], [{ task_id: 1, taskname: '现在就出发', status: 'failed', started_at }])
  const visibleText = async () => (await html()).replace(/<[^>]+>|\s/g, '')
  const all = await visibleText()
  expect(all).toContain('全部15')
  expect(all).toContain('成功2')
  expect(all).toContain('异常2')
  state.actFilter = 'error'
  const errors = await visibleText()
  expect(errors).toContain('整理失败')
  expect(errors).toContain('转存失败')
  expect(errors).not.toMatch(/待确认|待处理|重复整理|无新增|整理成功/)
  state.actFilter = 'success'
  const successes = await visibleText()
  expect(successes).toContain('整理成功')
  expect(successes).toContain('自动转存完成')
  expect(successes).not.toMatch(/待确认|待处理|重复整理|无新增|转存失败|整理失败/)
})

it('UX-05 转存和异常记录都显示中文步骤，未知步骤不会泄露内部名称', async () => {
  const { html } = await mountActivity([], [
    { id: 1, status: 'skipped', stage: 'dynamic_search_gate', started_at },
    { id: 2, status: 'error', stage: 'unknown_stage', started_at },
  ], [{ task_id: 2, taskname: '山海', status: 'failed', started_at, stage: 'select_account' }])
  const output = await html()
  expect(output).toContain('动态搜源检查')
  expect(output).toContain('选择网盘账号')
  expect(output).not.toMatch(/dynamic_search_gate|unknown_stage|select_account/)
})

function syncTask(sourceId: number) {
  return {
    id: 5, name: '同步', enabled: true, mode: 'two_way',
    source: { type: 'netdisk', path: '/', account_id: sourceId },
    target: { type: 'netdisk', path: '/', account_id: 2 },
    strategy: { one_way_delete_extras: true, delete_source_after_sync: true },
  }
}

it('R5-P2-06 编辑旧网盘任务时改为单向，不意外开启删除', async () => {
  const { state, html } = await mount(CreateSyncSheet, { open: true, editTask: syncTask(1) })
  expect(state.mode).toBe('one_way')
  expect(await html()).toMatch(/<option[^>]*value="two_way"[^>]*disabled/)
  expect(await html()).toContain('网盘原生同步仅支持单向模式')
  state.handleSubmit()
  expect(update.mock.calls[0][0].payload).toMatchObject({
    mode: 'one_way', strategy: { one_way_delete_extras: false, delete_source_after_sync: false },
  })
})

it.each([['local', 'local'], ['local', 'openlist'], ['openlist', 'local'], ['openlist', 'openlist']])(
  'R5-P2-06 %s 和 %s 可以双向同步，改成网盘间同步时恢复单向',
  async (sourceType, targetType) => {
    const { state, html } = await mount(CreateSyncSheet, { open: true })
    Object.assign(state, { name: '同步', sourceType, targetType, sourcePath: '/a', targetPath: '/b', mode: 'two_way' })
    await nextTick()
    expect(await html()).not.toMatch(/<option[^>]*value="two_way"[^>]*disabled/)
    state.handleSubmit()
    expect(create.mock.calls[0][0].mode).toBe('two_way')
    Object.assign(state, { sourceType: 'netdisk', targetType: 'netdisk', sourceAccountId: 1, targetAccountId: 2 })
    await nextTick()
    expect(state.mode).toBe('one_way')
    state.handleSubmit()
    expect(create.mock.calls[1][0].mode).toBe('one_way')
  },
)

it('R5-P2-07 播放子号不能选作同步源，旧任务也不能提交', async () => {
  const { state, html } = await mount(CreateSyncSheet, { open: true, editTask: syncTask(42) })
  const source = (await html()).split('源网盘账号')[1].split('</select>')[0]
  expect(source).toMatch(/<option[^>]*value="42"[^>]*disabled[^>]*>[^<]*仅用于播放/)
  state.handleSubmit()
  expect(update).not.toHaveBeenCalled()
  expect(toast.error).toHaveBeenCalledWith(expect.stringContaining('不能作为同步源'))
  state.sourceAccountId = 1
  state.handleSubmit()
  expect(update).toHaveBeenCalledOnce()
})

it.each(['sub_player', 'playback_only', 'cas_backup'])('R5-P2-07 新任务提交时再次检查源账号角色 %s', async role => {
  const { state } = await mount(CreateSyncSheet, { open: true })
  state.accountsData = [{ ...accounts[0], account_role: role }, accounts[1]]
  Object.assign(state, { name: '同步', sourceAccountId: 1, targetAccountId: 2 })
  state.handleSubmit()
  expect(create).not.toHaveBeenCalled()
  expect(toast.error).toHaveBeenCalledWith(expect.stringContaining('不能作为同步源'))
})
