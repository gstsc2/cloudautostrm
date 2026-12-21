import { afterEach, expect, it, vi } from 'vitest'
import { h, nextTick, ref, type Component } from 'vue'
import { createMemoryHistory, createRouter, RouterView } from 'vue-router'
import { renderer, root, type ElementNode } from '../dl302/__tests__/workbenchHost'
import { stageText } from '@/lib/monitorOrganize'
import SettingsPage from '@/pages/SettingsPage.vue'
import Progress from '../../drama/DramaProgressSummaryItem.vue'
import Health from '../../mediaTargets/LibraryHealthSection.vue'
import Dedup from '../../mediaTargets/LibraryDedupSection.vue'
import Probe from '../../playback/Dl2PlaybackProbeCard.vue'

const { confirm, refresh, mutate, scan, latest } = vi.hoisted(() => ({
  confirm: vi.fn(async () => false), refresh: vi.fn(), mutate: vi.fn(), scan: vi.fn(), latest: vi.fn(),
}))
vi.mock('vue', async original => ({
  ...await original<typeof import('vue')>(),
  Transition: { inheritAttrs: false, setup: (_, { slots }) => () => slots.default?.() },
}))
// The Node renderer has no layout for Radix's collapsible animation.
vi.mock('radix-vue', async original => ({
  ...await original<typeof import('radix-vue')>(), CollapsibleContent: () => null,
}))
vi.mock('@/api/http', () => ({ http: {} }))
vi.mock('@/stores/auth', () => ({
  useAuthStore: () => ({ permissions: ['task:read', 'task:write', 'drive_account:read'] }),
}))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }) }))
vi.mock('@/composables/useConfirmDialog', () => ({ useConfirmDialog: () => ({ confirm }) }))
vi.mock('@/composables/useUiPreferences', () => ({ useUiPreferences: () => ({ patchPrefs: vi.fn() }) }))
vi.mock('@tanstack/vue-query', () => ({ useQueryClient: () => ({}) }))
vi.mock('@/api/dl2Probe', () => ({ fetchDl2ExtendedStats: async () => null, fetchDl2DiagnosticHints: async () => null }))
vi.mock('@/api/opsCenter', () => ({ fetchLibraryHealthLatest: latest, fetchResourceSearchHealth: async () => ({ items: [] }) }))
vi.mock('@/api/extensions', () => ({ fetchDriveAccounts: async () => [
  { id: 7, name: '123', enabled: true, drive_type: '123' },
  { id: 8, name: '备份', enabled: true, drive_type: '115' },
] }))
vi.mock('@/api/libraryGovernance', () => ({ fetchLibraryDedupJob: async () => ({ job: null }), scanLibraryDedup: scan }))
vi.mock('@/components/ui/BaseModal.vue', () => ({ default: () => null }))
vi.mock('@/hooks/queries/settings', () => ({
  useResourceSearchSourcesQuery: () => ({
    data: sources, refetch: async () => ({ data: sources.value = await refresh() }),
  }),
}))
vi.mock('@/hooks/mutations/settings', () => ({
  usePatchResourceSearchSourceMutation: () => ({ mutate, isPending: ref(false) }),
}))

const sourceList = (username = '', server = 'https://re0.me') => ({ sources: [
  { key: 're0', enabled: true, username, server }, { key: 'net', enabled: false },
] })
const sources = ref(sourceList())
const settle = () => new Promise(resolve => setImmediate(resolve))
const nodes = (tag: string) => root.all().filter(n => n.tag === tag)
const button = (text: string) => nodes('button').find(n => n.content.includes(text))!
let app: ReturnType<typeof renderer.createApp>
afterEach(() => {
  app?.unmount()
  vi.unstubAllGlobals()
  vi.clearAllMocks()
})

function mount(component: Component, props = {}) {
  app = renderer.createApp(component, props)
  return app.mount(root).$.setupState as Record<string, any>
}

it.each([
  { needs_verify: true }, { progress_state: 'conflict' }, { progress_evidence: { state: 'conflict' } },
  { slots_verified: false }, { missing_episodes: Array.from({ length: 18 }, (_, i) => i + 1) },
])('withholds the progress bar, percentage and missing episodes for %j', flags => {
  mount(Progress, { item: {
    total_episodes: 12, saved_files_count: 5, saved_episodes: 0, progress_percent: 0, missing_episodes: [1], ...flags,
  } })
  expect(root.content).toContain('进度待核验')
  expect(root.content).toContain('已有 5 个文件，需先核验分集记录后再统计缺集')
  expect(root.content).not.toMatch(/已入库|0%|缺 E01|18 集/)
  expect(nodes('div').some(n => n.props.style?.width)).toBe(false)
})

it('keeps verified episode counts and gaps visible', () => {
  mount(Progress, { item: { total_episodes: 12, saved_episodes: 6, progress_percent: 50, missing_episodes: [2] } })
  expect(root.content).toMatch(/已入库 6 集.*50%.*缺 E02/)
  expect(nodes('div').some(n => n.props.style?.width === '50%')).toBe(true)
})

const cookie = () => nodes('input').find(n => n.props['aria-label'] === 'API Key 或浏览器 Cookie')!
const action = () => nodes('input').find(n => n.props.placeholder === '使用 API Key 时无需填写')!
const searchPath = '/settings?section=engines&sub=search'
async function mountSearch() {
  sources.value = sourceList()
  vi.stubGlobal('window', new EventTarget())
  vi.stubGlobal('document', new EventTarget())
  vi.stubGlobal('Document', class {})
  vi.stubGlobal('ShadowRoot', class {})
  const history = createMemoryHistory()
  history.push('/other')
  history.push(searchPath)
  const router = createRouter({ history, routes: [
    { path: '/other', component: { render: () => null } }, { path: '/settings', component: SettingsPage },
  ] })
  await router.push(searchPath)
  history.push('/settings?section=engines&sub=ai')
  history.go(-1, false)
  app = renderer.createApp({ render: () => h(RouterView) })
  app.use(router)
  app.mount(root)
  await vi.waitFor(() => expect(cookie()).toBeDefined(), { timeout: 5000 })
  return router
}

function unloadBlocked() {
  const event = new Event('beforeunload', { cancelable: true })
  Object.defineProperty(event, 'returnValue', { value: '', writable: true })
  window.dispatchEvent(event)
  return event.defaultPrevented
}
async function edit(node: ElementNode, value: string) {
  node.value = value
  node.props.onInput({ target: node })
  await nextTick()
}

it('preserves RE0 edits on refresh and guards reload, history, engine tabs and automatic check-in', async () => {
  const router = await mountSearch()
  expect(unloadBlocked()).toBe(false)
  await edit(action(), 'a'.repeat(40))
  expect(unloadBlocked()).toBe(true)
  await edit(cookie(), 'session=draft')
  refresh.mockResolvedValueOnce(sourceList('', 'https://updated.example'))
  await nodes('button').find(n => n.props.title === '刷新资源搜索配置')!.props.onClick()
  await nextTick()
  expect(refresh).toHaveBeenCalledOnce()
  expect(nodes('input').find(n => n.props.placeholder === 'https://re0.me')!.value).toBe('https://re0.me')
  for (const navigate of [
    () => router.back(), () => router.forward(), () => button('自动签到 →').props.onClick(),
    () => button('TMDB 元数据').props.onClick(),
  ]) {
    confirm.mockClear()
    navigate()
    await settle()
    expect(confirm).toHaveBeenCalledOnce()
    expect(router.currentRoute.value.fullPath).toBe(searchPath)
    expect(cookie().value).toBe('session=draft')
    expect(action().value).toBe('a'.repeat(40))
    expect(unloadBlocked()).toBe(true)
  }
  confirm.mockResolvedValueOnce(true)
  await router.push('/other')
  expect(router.currentRoute.value.path).toBe('/other')
  expect(unloadBlocked()).toBe(false)
})

it('keeps pasted cURL fields together across background updates and refreshes unedited sources', async () => {
  await mountSearch()
  cookie().props.onPaste({
    preventDefault: vi.fn(),
    clipboardData: { getData: () => `curl https://site.example/checkin -b 'session=draft' -H 'next-action: ${'c'.repeat(40)}'` },
  })
  await nextTick()
  sources.value = { sources: [
    { key: 're0', enabled: true, username: 'other', server: 'https://updated.example' },
    { key: 'net', enabled: false, server: 'https://net.example' },
  ] }
  await nextTick()
  expect(cookie().value).toBe('session=draft')
  expect(action().value).toBe('c'.repeat(40))
  expect(nodes('input').find(n => n.props.placeholder === 'https://re0.me')!.value).toBe('https://site.example')
  expect(nodes('textarea').some(n => n.value === 'https://net.example')).toBe(true)
  expect(unloadBlocked()).toBe(true)
})

it('clears only submitted credentials, retaining other drafts and edits made while saving', async () => {
  await mountSearch()
  await edit(cookie(), 'session=one')
  await edit(action(), 'b'.repeat(40))
  const save = (title: string) => nodes('section').find(n => n.content.startsWith(title))!
    .all().find(n => n.tag === 'button' && n.content.trim() === '保存')!.props.onClick()
  save('网络搜索 (net)')
  mutate.mock.calls[0][1].onSuccess(sourceList())
  await nextTick()
  expect(cookie().value).toBe('session=one')
  expect(action().value).toBe('b'.repeat(40))
  save('RE0 / 影巢')
  expect(mutate.mock.calls[1][0].payload).toMatchObject({ username: 'b'.repeat(40), token: 'session=one' })
  await edit(cookie(), 'session=two')
  mutate.mock.calls[1][1].onSuccess(sourceList('b'.repeat(40)))
  await nextTick()
  expect(cookie().value).toBe('session=two')
  expect(unloadBlocked()).toBe(true)
  save('RE0 / 影巢')
  mutate.mock.calls[2][1].onSuccess(sourceList('b'.repeat(40)))
  await nextTick()
  expect(cookie().value).toBe('')
  expect(unloadBlocked()).toBe(false)
})

it('opens dedup from a health row and updates the scan scope on subsequent routes', async () => {
  const dir = '/媒体库/大王饶命 & 特辑/第三季'
  latest.mockResolvedValue({ trend: [], latest: { root: '/', duration_ms: 1, counts: { duplicate: 2 },
    samples: { duplicate: [
      { account_id: 7, account_name: '123', path: dir + '/S03E11.mkv', size: 800 },
      { account_id: 7, account_name: '123', path: dir + '/S03E11.mp4', size: 400 },
    ] },
  } })
  scan.mockResolvedValue({ groups: [], message: '完成' })
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/health', component: Health }, { path: '/settings', component: Dedup },
  ] })
  await router.push('/health')
  app = renderer.createApp({ render: () => h(RouterView) })
  app.use(router)
  app.mount(root)
  await settle()
  button('去去重').props.onClick()
  await settle()
  expect(router.currentRoute.value.query).toMatchObject({ section: 'media_library', sub: 'dedup', account_id: '7', dir })
  expect(root.content).toMatch(/健康巡检.*同一集.*不同大小.*手动比较/)
  async function expectScope(id: number, path: string) {
    const account = nodes('select')[0] as ElementNode & { selectedIndex: number }
    expect(account.options[account.selectedIndex]?.value).toBe(id)
    expect(nodes('input').find(n => n.props.placeholder === '/')!.value).toBe(path)
    await button('扫描重复文件').props.onClick()
    expect(scan).toHaveBeenLastCalledWith(expect.objectContaining({ account_id: id, root_path: path }))
  }
  await expectScope(7, dir)
  await router.push('/settings?section=media_library&sub=dedup&account_id=8&dir=/other')
  await expectScope(8, '/other')
  expect(root.content).not.toContain('来自健康巡检')
  await router.push('/settings?section=media_library&sub=dedup&from=health&account_name=123&dir=/legacy')
  await expectScope(7, '/legacy')
})

it('labels HTTP 206 even without a recognized probe method', async () => {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: Probe }] })
  await router.push('/')
  app = renderer.createApp(Probe)
  app.use(router)
  const state = app.mount(root).$.setupState as Record<string, any>
  state.probeResult = { ok: true, stage4_upstream: { ok: true, http_status: 206, probe_method: 'range' } }
  await nextTick()
  expect(root.content).toContain('206（分段试读正常）')
  expect(root.content).not.toMatch(/206\s*（未知/)
})

it('localizes the organize run identification stage', () => {
  expect(stageText('lineage')).toBe('来源溯源')
})
