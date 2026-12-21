import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { compile, createSSRApp, ref, ssrContextKey, type Component } from 'vue'
import { compileScript, parse } from 'vue/compiler-sfc'
import { renderToString } from 'vue/server-renderer'
import { ElementNode, renderer, root } from '@/components/business/settings/dl302/__tests__/workbenchHost'
import SubreqSection from '@/components/business/settings/SubreqSection.vue'
import OrganizeTasksSection from '@/components/business/monitor/OrganizeTasksSection.vue'
import TuningModal from '@/components/business/settings/dl302/Dl302AccountTuningModal.vue'
import Hub from '@/pages/SubscriptionsHubPage.vue'
import hubSource from '@/pages/SubscriptionsHubPage.vue?raw'
import { hasAnyDirtySettings } from '@/composables/useSettingsDirtyGuard'

const api = vi.hoisted(() => ({
  channels: vi.fn(), queue: vi.fn(), save: vi.fn(), request: vi.fn(),
  createSource: vi.fn(), updateSource: vi.fn(), browse: vi.fn(),
  confirm: vi.fn(), leave: vi.fn(), info: vi.fn(),
  success: vi.fn(), error: vi.fn(), syncKeywordSub: vi.fn(), fetchKeywordSubs: vi.fn(),
}))
const restricted = [
  { id: 41, name: '123 网盘', drive_type: '123pan', enabled: true, account_role: 'sub_player' },
  { id: 42, name: '光鸭云盘-2', drive_type: 'guangya', enabled: true, account_role: 'sub_player' },
  { id: 43, name: '播放号', drive_type: '115', enabled: true, role: 'playback_only' },
  { id: 44, name: '备份号', drive_type: '115', enabled: true, account_role: 'cas_backup' },
]
const accounts = [
  ...restricted,
  { id: 45, name: '主号', drive_type: 'guangya', enabled: true, account_role: 'master' },
  { id: 46, name: '独立账号', drive_type: '115', enabled: true, account_role: 'standalone' },
]
const channels = (name = '') => ['web', 'telegram', 'webhook', 'emby'].map(channel =>
  ({ channel, enabled: true, auto_approve: false, default_account: name }))

vi.mock('@/api/http', () => ({ http: {} }))
vi.mock('vue-router', () => ({ useRouter: () => ({}), useRoute: () => ({ query: {} }), onBeforeRouteLeave: api.leave }))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({
  permissions: ['drive_account:read', 'subreq:read', 'subreq:write', 'task:write'],
}) }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast: { info: api.info, success: api.success, error: api.error } }) }))
vi.mock('@/composables/useConfirmDialog', () => ({ useConfirmDialog: () => ({ confirm: api.confirm }) }))
vi.mock('@/composables/useLicensePolicy', () => ({ useLicensePolicy: () => ({ status: ref(null), isPro: ref(true) }) }))
vi.mock('@/api/extensions', () => ({ fetchDriveAccounts: async () => accounts }))
vi.mock('@/api/extensionsHub', () => ({
  fetchSubreqSettings: async () => ({ enabled: true }), fetchSubreqChannels: api.channels,
  fetchSubreqRequests: api.queue, updateSubreqChannel: api.save, createSubreq: api.request,
  fetchDoubanSubs: async () => [], fetchMoviePilotSubs: async () => [],
}))
vi.mock('@/api/opsCenter', () => ({
  fetchKeywordSubs: api.fetchKeywordSubs, syncKeywordSub: api.syncKeywordSub,
  fetchRssSubs: async () => [], fetchTmdbSubs: async () => [],
  fetchRedundantSettings: async () => null,
}))
vi.mock('@/api/magnetTelegram', () => ({ fetchMagnetSubscriptions: async () => [] }))
vi.mock('@/api/monitorOrganize', () => ({
  fetchMonitorSources: async () => [], fetchOrganizeTasks: async () => [], fetchEpisodeMode: async () => ({}),
  createMonitorSource: api.createSource, updateMonitorSource: api.updateSource, createOrganizeTask: vi.fn(),
}))
vi.mock('@/api/organizeHub', () => ({ fetchStorageSources: api.browse }))
vi.mock('@/api/tmdb', () => ({ fetchTMDBConfig: async () => null }))
vi.mock('@/hooks/queries/extensions', () => ({ useDriveAccountsQuery: () => ({ data: ref(accounts) }) }))
vi.mock('@/hooks/queries/settings', () => ({ useNamingCenterAdvancedQuery: () => ({ data: ref(null) }) }))
vi.mock('@/components/business/monitor/OrganizeRunDrawer.vue', () => ({ default: () => null }))
vi.mock('@/components/ui/BaseModal.vue', () => ({
  default: { inheritAttrs: false, props: { open: Boolean }, setup: (p: any, { slots }: any) =>
    () => p.open ? [slots.default?.(), slots.footer?.()] : null },
}))
vi.mock('@/components/business/subscriptions/CreateSubscriptionModal.vue', () => ({ default: () => null }))
vi.mock('@/components/business/subscriptions/EditSubscriptionModal.vue', () => ({ default: () => null }))
vi.mock('@/components/business/subscriptions/SubscriptionItemsPreviewModal.vue', () => ({ default: () => null }))
vi.mock('@/components/business/subscriptions/MagnetSourcesModal.vue', () => ({ default: () => null }))
vi.mock('@/components/ui/page-header/PageHeader.vue', () => ({ default: () => null }))
vi.mock('@/components/ui/input', () => ({ Input: { template: '<input />' } }))
vi.mock('@/components/ui/toggle-switch', () => ({ ToggleSwitch: () => null }))
vi.mock('@/components/ui/button', () => ({ Button: { template: '<button><slot /></button>' } }))
vi.mock('@/components/ui/page-frame/PageFrame.vue', () => ({ default: { template: '<slot />' } }))
vi.mock('@/components/ui/alert-dialog', () => ({ AlertDialog: () => null }))
vi.mock('@/components/business/settings/SubreqSection.vue', async importOriginal => {
  const { default: section } = await importOriginal<typeof import('@/components/business/settings/SubreqSection.vue')>()
  return { default: { ...section, render: () => null } }
})

const settle = () => new Promise(resolve => setImmediate(resolve))
let app: ReturnType<typeof renderer.createApp>

// Run mounted hooks in the Node host, then render the Vue template with the updated form.
async function mount(component: Component, render: ReturnType<typeof compile> = () => null) {
  app = renderer.createApp({ ...component, render })
  app.provide(ssrContextKey, {})
  const state = app.mount(root).$.setupState as Record<string, any>
  await settle()
  const html = () => renderToString(createSSRApp({ ...component, setup: () => state })
    .component('RouterLink', () => null))
  return { state, html }
}

beforeEach(() => {
  api.fetchKeywordSubs.mockResolvedValue([])
  api.channels.mockResolvedValue(channels())
  api.queue.mockResolvedValue({ items: [], total: 0 })
  api.save.mockImplementation(async (channel, payload) => ({ channel, ...payload }))
  api.createSource.mockResolvedValue({ id: 10 })
  api.request.mockResolvedValue({ title: '山海' })
})
afterEach(() => {
  app?.unmount()
  Reflect.deleteProperty(ElementNode.prototype, 'style')
  vi.clearAllMocks()
})

it('R6-P2-09 四个通道仅回显不可用的旧账号，手动求片不能选择或继承这些账号', async () => {
  api.channels.mockResolvedValue(channels('123 网盘'))
  const { state, html } = await mount(SubreqSection)
  state.showCreateBox = true
  state.createForm.title = '山海'
  const output = await html()
  expect(output.match(/<option[^>]*disabled[^>]*>\s*123 网盘（仅用于播放子号，不可用于求片转存，请改选）/g)).toHaveLength(4)
  expect(output.match(/<p[^>]*>\s*默认网盘账号仅用于播放子号/g)).toHaveLength(4)
  expect(output.match(/<option value="主号"/g)).toHaveLength(5)
  const web = state.channelDrafts[0]
  for (const { name } of restricted) {
    expect(output.match(new RegExp(`<option[^>]*value="${name}"(?![^>]*disabled)`, 'g'))).toBeNull()
    web.default_account = name
    await state.saveChannel(web)
    state.createForm.requested_account = name
    await state.handleCreateSubmit()
  }
  expect(api.save).not.toHaveBeenCalled()
  web.default_account = '主号'
  state.createForm.requested_account = ''
  await state.handleCreateSubmit()
  expect(api.request).not.toHaveBeenCalled()
  await state.saveChannel(web)
  await state.handleCreateSubmit()
  expect(api.request).toHaveBeenCalledOnce()
})

it.each(['account', 'offline'])('R6-P2-10 %s 模式过滤账号，预填的旧账号不能浏览目录或保存', async source_type => {
  const { state, html } = await mount(OrganizeTasksSection)
  state.openTaskDialog()
  state.selectInlineSourceType(source_type)
  const expected = source_type === 'offline' ? ['独立账号'] : ['主号', '独立账号']
  expect(state.selectableDriveAccounts.map((a: any) => a.name)).toEqual(expected)
  expect(state.taskDialog.sourceForm.account_name).toBe(expected[0])
  for (const { name } of restricted) {
    state.openCreateWithPreset({ source_type, account_name: name, dir_path: '/待整理', name: '整理' })
    expect(state.monitorAccountWarning).toContain('不可用于监控整理')
    await state.openTaskDirPicker('source_dir')
    await state.openTaskDirPicker('target_root')
    await state.submitTask()
  }
  const output = await html()
  expect(output).toContain('仅用于备份，不可用于监控整理')
  expect(output.replace(/<!--.*?-->/gs, '')).toMatch(/<button[^>]*disabled[^>]*>\s*保存\s*<\/button>/)
  state.taskDialog.isEdit = true
  state.taskDialog.form.source_id = 11
  await state.submitTask()
  expect(api.createSource).not.toHaveBeenCalled()
  expect(api.updateSource).not.toHaveBeenCalled()
  expect(api.browse).not.toHaveBeenCalled()
  state.openCreateWithPreset({ source_type, account_name: '独立账号', dir_path: '/待整理', name: '整理' })
  await state.submitTask()
  expect(api.createSource).toHaveBeenCalledWith(expect.objectContaining({ source_type, account_name: '独立账号' }))
})

it('R6-P2-10 本地目录不受之前选择的网盘账号限制', async () => {
  const { state } = await mount(OrganizeTasksSection)
  state.openCreateWithPreset({ source_type: 'account', account_name: '123 网盘', dir_path: '/影片', name: '整理' })
  state.selectInlineSourceType('local')
  await state.submitTask()
  expect(api.createSource).toHaveBeenCalledOnce()
  expect(api.createSource.mock.calls[0][0]).not.toHaveProperty('account_name')
})

it.each([
  ['guangya', 'existing_only', false, undefined, false, false],
  ['115', 'scheduled_mirror', false, 'existing_only', false, false],
  ['115', 'scheduled_mirror', false, undefined, true, false],
  ['quark', 'background_share', true, undefined, false, true],
] as const)('R6-P2-11 %s 按网盘及当前设置提供复制选项 (%s, %s, %s)', async (drive, seed_mode, share, override, mirror, jit) => {
  const acc = { id: 42, name: '播放号', account_role: 'sub_player', drive_type: drive }
  const draft = { offload_mode: 'auto' }
  const state = {
    accountDrafts: { 42: draft }, globalDraft: {}, driveBuiltinPolicy: () => ({ chips: [] }),
    workbench: ref({
      provider_capabilities: { [drive]: { seed_mode, supports_same_drive_share_jit: share } },
      compiled_policy: { effective_drives: override ? { [drive]: { seed_mode: override } } : {} },
    }),
  }
  const html = await renderToString(createSSRApp(TuningModal, { acc, state }))
  expect(html.includes('value="post_ingest_mirror"')).toBe(mirror)
  expect(html.includes('value="jit"')).toBe(jit)
  if (!mirror && !jit) expect(html).toContain('该网盘暂不支持自动跨号复制，仅使用子号已有影片')
  expect(draft.offload_mode).toBe('auto')
})

it('R6-P2-12 刷新保留未保存的字段，更新队列和已保存账号，保存后解除离开提醒', async () => {
  const { state } = await mount(SubreqSection)
  const [web, telegram] = state.channelDrafts
  web.default_account = '主号'
  Object.assign(telegram, { enabled: false, auto_approve: true, webhook_secret: '待保存' })
  api.channels.mockResolvedValue(channels('光鸭云盘-2'))
  api.queue.mockResolvedValue({ total: 1, items: [{ status: 'pending' }] })
  await state.loadAll(true)
  expect(state.pendingCount).toBe(1)
  expect(state.channelDrafts[0].default_account).toBe('主号')
  expect(state.channelDrafts[1]).toMatchObject({
    enabled: false, auto_approve: true, webhook_secret: '待保存', default_account: '光鸭云盘-2',
  })
  expect(state.requestAccountWarning).toContain('仅用于播放子号')
  expect(hasAnyDirtySettings()).toBe(true)
  telegram.default_account = '独立账号'
  await state.saveChannel(telegram)
  expect(api.save).toHaveBeenCalledWith('telegram', expect.objectContaining({ config: { webhook_secret: '待保存' } }))
  await state.saveChannel(web)
  expect(hasAnyDirtySettings()).toBe(false)
})

it('R6-P2-12 刷新结果缺少通道时仍保留草稿，迟到的结果不会覆盖新保存的账号', async () => {
  const { state } = await mount(SubreqSection)
  const web = state.channelDrafts[0]
  web.default_account = '主号'
  api.channels.mockResolvedValueOnce(channels().slice(1))
  await state.loadAll(true)
  expect(state.channelDrafts[0]).toMatchObject({ channel: 'web', default_account: '主号' })
  let finish!: (rows: ReturnType<typeof channels>) => void
  api.channels.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
  const refresh = state.loadAll(true)
  await state.saveChannel(web)
  finish(channels('123 网盘'))
  await refresh
  expect(state.channelDrafts[0].default_account).toBe('主号')
  expect(state.requestAccountWarning).toBe('')
  expect(hasAnyDirtySettings()).toBe(false)
})

async function mountHub() {
  // Compile the parent as a client component to exercise actual child mounting and refs.
  const { descriptor } = parse(hubSource)
  const { bindings } = compileScript(descriptor, { id: 'subscriptions' })
  const render = compile(descriptor.template!.content, { bindingMetadata: bindings, prefixIdentifiers: true })
  // Vue's v-show reads the element's inline display style.
  Object.defineProperty(ElementNode.prototype, 'style', { configurable: true, value: { display: '' } })
  return mount(Hub, render)
}

it.each([
  [{ ok: false, matched: 0, error: '搜索超时' }, 'error', '搜索失败：搜索超时，请稍后重试'],
  [{ ok: false }, 'error', '搜索超时或网盘/搜索源异常，请稍后重试'],
  [{ ok: false, error: 'ReadTimeout: upstream' }, 'error', '搜索超时或网盘/搜索源异常，请稍后重试'],
  [{ ok: true, matched: 0, error: '连接超时' }, 'error', '搜索失败：连接超时，请稍后重试'],
  [{ ok: true, matched: 2, error: '搜索超时' }, 'info', '已匹配 2 条，新建任务 0 个。部分搜索源未能完成搜索，请稍后重试'],
  [{ ok: true, partial: true, matched: 3, created_tasks: 1, failed_sources: 2 }, 'info', '已匹配 3 条，新建任务 1 个。2 个搜索源未能完成搜索，请稍后重试'],
  [{ ok: true, warning: '超时', matched: 1 }, 'info', '已匹配 1 条，新建任务 0 个。部分搜索源未能完成搜索，请稍后重试'],
  [{ ok: true, matched: 2, created_tasks: 1 }, 'success', '搜索完成：已匹配 2 条，新建任务 1 个'],
  [{ ok: true, matched: 0 }, 'success', '搜索完成：已匹配 0 条，新建任务 0 个'],
] as const)('立即搜索按实际结果提示 %j', async (response, kind, message) => {
  api.fetchKeywordSubs.mockResolvedValue([{ id: 7, name: '山海', keywords: ['山海'], quality: [], last_matches: [] }])
  api.syncKeywordSub.mockResolvedValue(response)
  await mountHub()
  const button = root.all().find(node => node.tag === 'button' && node.content.trim() === '立即搜索')!
  await button.props.onClick(new Event('click'))
  expect(api.syncKeywordSub).toHaveBeenCalledWith(7)
  for (const level of ['error', 'info', 'success'] as const) {
    if (level === kind) expect(api[level]).toHaveBeenCalledExactlyOnceWith(message)
    else expect(api[level]).not.toHaveBeenCalled()
  }
})

it('R6-P2-12 整页刷新、收起再展开保留求片草稿，离开或放弃时确认', async () => {
  const { state } = await mountHub()
  expect(api.channels).not.toHaveBeenCalled()
  const toggle = async () => {
    root.all().find(node => node.props.title?.endsWith('求片与审批'))!.props.onClick(new Event('click'))
    await settle()
  }
  await toggle()
  const panel = state.subreqSection
  const form = panel.$.setupState
  form.channelDrafts[0].default_account = '主号'
  form.showCreateBox = true
  Object.assign(form.createForm, { title: '山海', season: '2', requested_account: '独立账号' })
  await state.handleRefreshAll()
  expect(api.channels).toHaveBeenCalledTimes(2)
  await toggle()
  await toggle()
  expect(state.subreqSection).toBe(panel)
  expect(form.channelDrafts[0].default_account).toBe('主号')
  await form.saveChannel(form.channelDrafts[0])
  expect(form.showCreateBox).toBe(true)
  expect(form.createForm).toMatchObject({ title: '山海', season: '2', requested_account: '独立账号' })
  api.confirm.mockResolvedValue(false)
  expect(await api.leave.mock.calls[0][0]()).toBe(false)
  await form.cancelRequest()
  expect(form.createForm.title).toBe('山海')
  api.confirm.mockResolvedValue(true)
  await form.cancelRequest()
  expect(form.createForm.title).toBe('')
})
