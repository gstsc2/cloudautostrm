import { afterEach, expect, it, vi } from 'vitest'
import { h, nextTick, ref, type Component } from 'vue'
import { createMemoryHistory, createRouter, RouterView } from 'vue-router'
import { renderer, root, type ElementNode } from '../dl302/__tests__/workbenchHost'
import SettingsPage from '@/pages/SettingsPage.vue'
import TelegramPage from '@/pages/TelegramPage.vue'
import Probe from '../../playback/Dl2PlaybackProbeCard.vue'
import SyncSheet from '../../sync/CreateSyncSheet.vue'
import Audit from '../AuditLogSection.vue'

const { confirm, toast, probe, create, telegram } = vi.hoisted(() => ({
  confirm: vi.fn(async () => false),
  toast: { error: vi.fn(), success: vi.fn(), info: vi.fn() },
  probe: vi.fn(),
  create: vi.fn(),
  telegram: {
    fetchTelegramBotConfig: vi.fn(async () => ({
      include_keywords: ['bot'], enabled: true, auto_save_enabled: true, auto_execute_share: true, reply_in_chat: true,
    })),
    fetchTelegramUserMonitorConfig: vi.fn(async () => ({
      include_keywords: ['monitor'], enabled: true, auto_execute_share: true,
    })),
    fetchTelegramBotStatus: vi.fn(async () => ({})),
    fetchTelegramUserMonitorStatus: vi.fn(async () => ({ logged_in: true, telethon_available: true })),
    fetchTelegramCaptures: vi.fn(async () => []),
    fetchTelegramLogs: vi.fn(async () => []),
  },
}))
// The Node renderer has no CSS transitions.
vi.mock('vue', async original => ({
  ...await original<typeof import('vue')>(),
  Transition: { inheritAttrs: false, setup: (_, { slots }) => () => slots.default?.() },
}))
vi.mock('@/api/http', () => ({ http: {} }))
vi.mock('@/stores/auth', () => ({
  useAuthStore: () => ({ permissions: ['task:read', 'task:write', 'notify:read', 'notify:write'] }),
}))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast }) }))
vi.mock('@/composables/useConfirmDialog', () => ({ useConfirmDialog: () => ({ confirm }) }))
vi.mock('@/composables/useUiPreferences', () => ({ useUiPreferences: () => ({ patchPrefs: vi.fn() }) }))
vi.mock('@tanstack/vue-query', () => ({ useQueryClient: () => ({ invalidateQueries: vi.fn() }) }))
vi.mock('@/api/dashboard', () => ({ fetchSystemOverview: async () => ({}) }))
vi.mock('@/api/dl2Probe', () => ({
  runDl2PlaybackProbe: probe, fetchDl2ExtendedStats: async () => null, fetchDl2DiagnosticHints: async () => null,
}))
vi.mock('@/api/magnetTelegram', () => telegram)
vi.mock('@/api/monitorOrganize', () => ({
  fetchCategoryRules: async () => ({ movie: [{ name: '电影规则' }], tv: [{ name: '剧集规则' }] }),
  saveCategoryRules: async data => data,
  fetchGlobalIdentifyWords: async () => ({ rules: [{ pattern: '旧词', replacement: '新词' }] }),
  fetchLearnedAliases: async () => ({ items: [], blocked_keys: [] }),
  fetchEpisodeMode: async () => ({}), fetchNamingCenterAdvanced: async () => ({}),
}))
vi.mock('@/hooks/queries/settings', () => ({
  useMagicRegexRulesQuery: () => ({ data: ref(null) }), useTMDBConfigQuery: () => ({ data: ref(null) }),
}))
vi.mock('@/hooks/mutations/settings', () => ({ usePatchTMDBConfigMutation: () => ({}) }))
vi.mock('@/hooks/queries/extensions', () => ({
  useDriveAccountsQuery: () => ({ data: ref([
    { id: 1, name: '夸克', drive_type: 'quark', enabled: true },
    { id: 2, name: '115', drive_type: '115', enabled: true },
  ]) }),
}))
vi.mock('@/hooks/queries/tasks', () => ({ useTasksQuery: () => ({ data: ref([]) }) }))
vi.mock('@/hooks/mutations/sync', () => ({
  useCreateSyncTaskMutation: () => ({ mutate: create, isPending: ref(false) }),
  useUpdateSyncTaskMutation: () => ({ isPending: ref(false) }),
}))
vi.mock('@/components/ui/BaseModal.vue', () => ({
  default: { props: ['open'], inheritAttrs: false, setup: (props, { slots }) =>
    () => props.open ? [slots.default?.(), slots.footer?.()] : null },
}))
vi.mock('@/api/audit', () => ({
  fetchAuditLogs: async () => ({
    total: 2, items: ['drive_account.update · drive_account #8', ''].map((summary, id) => ({
      id, summary, action: 'drive_account.update', target_type: 'drive_account', success: true,
    })),
  }),
}))

let app: ReturnType<typeof renderer.createApp> | undefined
afterEach(() => {
  app?.unmount()
  app = undefined
  vi.unstubAllGlobals()
  vi.clearAllMocks()
})

const nodes = (tag: string) => root.all().filter(n => n.tag === tag)
const button = (text: string) => nodes('button').find(n => n.content.includes(text))!
const field = (placeholder: string) => nodes('input').find(n => n.props.placeholder?.includes(placeholder))!
const settle = () => new Promise(resolve => setImmediate(resolve))

async function mount(component: Component, props = {}, path = '/') {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component }] })
  await router.push(path)
  app = renderer.createApp(component, props)
  app.use(router)
  const state = app.mount(root).$.setupState as Record<string, any>
  await settle()
  return state
}

async function edit(node: ElementNode, value: string) {
  node.value = value
  if (node.props.onInput) node.props.onInput({ target: node })
  else node.dispatchEvent(new Event('input'))
  await nextTick()
}

async function choose(node: ElementNode, value: string | number) {
  for (const option of node.options) option.selected = option.value === value
  node.dispatchEvent(new Event('change'))
  await nextTick()
}

function unload() {
  const event = new Event('beforeunload', { cancelable: true })
  Object.defineProperty(event, 'returnValue', { value: 'untouched', writable: true })
  window.dispatchEvent(event)
  return event
}

it.each([['category_rules', '电影规则'], ['magic_regex', '旧词']])(
  'protects direct /settings?section=%s on unload, history leave and section change',
  async (section, initial) => {
    vi.stubGlobal('window', new EventTarget())
    vi.stubGlobal('document', new EventTarget())
    vi.stubGlobal('Document', class {})
    vi.stubGlobal('ShadowRoot', class {})
    const path = '/settings?section=' + section
    const history = createMemoryHistory()
    history.push('/other')
    history.push(path)
    const router = createRouter({ history, routes: [
      { path: '/other', component: () => null }, { path: '/settings', component: SettingsPage },
    ] })
    await router.push(path)
    history.push('/settings?section=system')
    history.go(-1, false)
    app = renderer.createApp({ render: () => h(RouterView) })
    app.use(router)
    app.mount(root)
    const input = () => nodes('input').find(n => n.value === initial)
    await vi.waitFor(() => expect(input()).toBeDefined(), { timeout: 5000 })
    expect(unload().defaultPrevented).toBe(false)
    const rule = input()!
    await edit(rule, '草稿')
    const event = unload()
    expect(event.defaultPrevented).toBe(true)
    expect(event.returnValue).toBe('')
    router.back()
    await settle()
    expect(confirm).toHaveBeenCalledOnce()
    expect(history.location).toBe(path)
    router.forward()
    await settle()
    expect(confirm).toHaveBeenCalledTimes(2)
    expect(router.currentRoute.value.fullPath).toBe(path)
    expect(rule.value).toBe('草稿')
    if (section === 'category_rules') await button('保存').props.onClick()
    else await edit(rule, initial)
    expect(unload().defaultPrevented).toBe(false)
    await edit(nodes('input').find(n => n.value === (section === 'category_rules' ? '草稿' : initial))!, '再次修改')
    expect(unload().defaultPrevented).toBe(true)
    app.unmount()
    app = undefined
    expect(unload().defaultPrevented).toBe(false)
  },
)

const passed = { ok: true, elapsed_ms: 213.22, stage4_upstream: { ok: true, http_status: 200 } }
it('clears the successful probe immediately and ignores results from earlier inputs', async () => {
  probe.mockResolvedValue(passed)
  const state = await mount(Probe)
  await button('本地 .strm').props.onClick()
  await nextTick()
  const path = field('相对 STRM')
  await edit(path, '电影/正片.strm')
  await button('检查播放').props.onClick()
  expect(root.content).toContain('播放检查通过')
  expect(root.content).toContain('200')
  await edit(path, '电影/R3-no-such-file-20261220.strm')
  expect(root.content).not.toMatch(/播放检查通过|213\.22|200/)
  let finish!: (value: typeof passed) => void
  probe.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
  const pending = button('检查播放').props.onClick()
  await edit(path, '')
  finish(passed)
  await pending
  expect(state.probeResult).toBeNull()
  expect(toast.success).toHaveBeenCalledOnce()
  for (const [key, next] of Object.entries({
    inputMode: 'drive', driveKey: 'quark', drivePath: '/电影', targetUrl: '/dl2', nocache: false, probeUpstream: false,
  })) {
    state.probeResult = passed
    state[key] = next
    expect(state.probeResult).toBeNull()
  }
})

it('refreshes Telegram status, captures and logs while preserving both keyword drafts', async () => {
  await mount(TelegramPage, { embedded: true }, '/?channel=telegram')
  const tab = nodes('select').find(n => n.props['aria-label'] === 'Telegram 功能')!
  await edit(field('4K, 2160p'), '机器人草稿')
  await choose(tab, 'monitor')
  await edit(field('包含关键词'), '个人号草稿')
  await choose(tab, 'captures')
  await button('刷新状态').props.onClick()
  await button('刷新日志').props.onClick()
  for (const [key, fetch] of Object.entries(telegram)) {
    expect(fetch).toHaveBeenCalledTimes(key.endsWith('Config') ? 1 : 3)
  }
  await choose(tab, 'bot')
  expect(field('4K, 2160p').value).toBe('机器人草稿')
  await choose(tab, 'monitor')
  expect(field('包含关键词').value).toBe('个人号草稿')
})

it('clears native targets on switching to local and blocks both the button and the handler', async () => {
  const state = await mount(SyncSheet, { open: true })
  await edit(field('输入任务名称'), '同步')
  const [source, sourceAccount, target, targetAccount] = nodes('select')
  await choose(sourceAccount, 1)
  await choose(targetAccount, 2)
  await edit(field('输入目标路径'), '/115')
  expect(button('创建任务').props.disabled).toBeFalsy()
  await choose(source, 'local')
  expect(state.targetType).toBe('')
  expect(state.targetAccountId).toBeNull()
  expect(state.targetPath).toBe('/')
  expect(target.options.find(o => o.value === 'netdisk')!.props.disabled).toBe(true)
  expect(button('创建任务').props.disabled).toBe(true)
  button('创建任务').props.onClick()
  expect(toast.error).toHaveBeenCalledWith(expect.stringContaining('目标'))
  state.targetType = 'netdisk'
  state.targetAccountId = 2
  state.handleSubmit()
  expect(create).not.toHaveBeenCalled()
  await nextTick()
  await choose(target, 'openlist')
  expect(button('创建任务').props.disabled).toBeFalsy()
  button('创建任务').props.onClick()
  expect(create.mock.calls[0][0]).toMatchObject({ source: { type: 'local' }, target: { type: 'openlist' } })
})

it('localizes the audit target separately from the drive account action', async () => {
  await mount(Audit)
  expect(nodes('li')[0].content).toContain('修改网盘账号 · 网盘账号 #8')
  expect(nodes('li')[1].content).toMatch(/^网盘账号/)
  expect(root.content).not.toContain('drive_account')
})
