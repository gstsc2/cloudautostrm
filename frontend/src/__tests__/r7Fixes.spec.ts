import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { h, nextTick, ref, type Component } from 'vue'
import { createMemoryHistory, createRouter, RouterView } from 'vue-router'
import { VueQueryPlugin } from '@tanstack/vue-query'
import { body, ElementNode, renderer, root } from '@/components/business/settings/dl302/__tests__/workbenchHost'
import Accounts from '@/components/business/settings/DriveAccountsSection.vue'
import Records from '@/pages/OrganizeRecordsPage.vue'
import Logs from '@/pages/OperationLogsPage.vue'
import Tasks from '@/pages/TasksPage.vue'
import Agent from '@/pages/AgentPage.vue'
import SyncPage from '@/pages/SyncPage.vue'
import SyncSheet from '@/components/business/sync/CreateSyncSheet.vue'
import FileManager from '@/pages/FileManagerPage.vue'
import Discover from '@/components/business/drama/MediaDiscover.vue'
import { useTmdbDiscoverQuery } from '@/hooks/queries/media'

const { get, confirm, ignore, batch, mutate, browse } = vi.hoisted(() => ({
  browse: vi.fn(),
  get: vi.fn(), confirm: vi.fn(async () => false), ignore: vi.fn(async () => ({ ignored: 0 })),
  batch: vi.fn(async () => ({ ok_ids: [1, 2, 3] })), mutate: vi.fn(),
}))

vi.mock('vue', async original => ({
  ...await original<typeof import('vue')>(),
  // The Node host has no HTML parser for Vue's static fragments.
  createStaticVNode: (html: string) => h('span', html),
  defineAsyncComponent: () => () => null,
  Transition: { inheritAttrs: false, setup: (_, { slots }) => () => slots.default?.() },
}))
vi.mock('@/api/http', () => ({ http: { get } }))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ permissions: ['task:read', 'task:write', 'sync:write'] }) }))
vi.mock('@/composables/useConfirmDialog', () => ({ useConfirmDialog: () => ({ confirm }) }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }) }))
vi.mock('@/composables/useUiPreferences', () => ({
  useUiPreferences: () => ({ prefs: {}, syncedFromServer: ref(false), patchPrefs: vi.fn() }),
}))
vi.mock('@/composables/useDriveTopologyMode', () => ({ useDriveTopologyMode: () => ({ isReady: ref(false) }) }))
vi.mock('@/composables/useAgentDrawer', () => ({
  useAgentDrawer: () => ({ activeSessionId: ref(null), consumePendingPrompt: () => null }),
}))
vi.mock('@/api/aiAgent', () => ({
  fetchAgentSettings: async () => ({ available: true, enabled: true, max_tool_steps: 8 }),
  fetchAgentTools: async () => ({ items: [] }), fetchAgentSessions: async () => ({ items: [] }),
  fetchWecomAgentConfig: async () => null, updateAgentSettings: async data => data,
}))
vi.mock('@/api/organizeHub', () => ({
  fetchStorageSources: async () => [
    { storage_kind: 'cloud', source_key: 'account:1', account_id: 1, drive_type: '115', root_path: '/' },
  ],
  fetchManualOrganizeState: async () => ({ running: false }),
  browseStorageDir: browse,
  fetchLibraryStatusIndex: async () => ({}),
  fetchOrganizeRecords: async () => ({
    total: 3, counts: { all: 3, failed: 3 },
    items: ['a', 'b', 'c'].map(record_id => ({ record_id, status: 'failed', storage_kind: 'local' })),
  }),
  ignoreOrganizeRecords: ignore,
}))
vi.mock('@/api/tasks', async original => ({
  ...await original<typeof import('@/api/tasks')>(), batchDramaTasksAction: batch,
}))
vi.mock('@/hooks/mutations/sync', () => ({
  useCreateSyncTaskMutation: () => ({ mutate, isPending: ref(false) }),
  useUpdateSyncTaskMutation: () => ({ mutate, isPending: ref(false) }),
  useDeleteSyncTaskMutation: () => ({}),
  useCancelSyncExecutionMutation: () => ({}),
}))
vi.mock('@/components/business/sync/SyncLogDialog.vue', () => ({ default: () => null }))
const tmdb = () => ({
  data: ref({ items: [{ id: 1, title: '山海' }], total_pages: 1001 }),
  isLoading: ref(false), isFetching: ref(false),
})
vi.mock('@/hooks/queries/media', () => ({
  useMediaDiscoverQuery: () => ({ data: ref() }), useDoubanListQuery: () => ({ data: ref() }),
  useTmdbSearchQuery: () => tmdb(), useTmdbDiscoverQuery: vi.fn(() => tmdb()),
}))
vi.mock('@/components/ui/button', () => ({ Button: 'button' }))
vi.mock('@/components/ui/toggle-switch', () => ({ ToggleSwitch: 'button' }))
vi.mock('@/components/ui/alert-dialog', () => ({
  AlertDialog: { props: ['open'], template: '<section v-if="open"><slot /></section>' },
  AlertDialogContent: 'dialog', AlertDialogHeader: 'header', AlertDialogTitle: 'h2',
  AlertDialogDescription: 'p', AlertDialogFooter: 'footer', AlertDialogAction: 'button', AlertDialogCancel: 'button',
}))
vi.mock('@/components/ui/page-header/PageHeader.vue', () => ({ default: () => null }))
vi.mock('@/components/ui/page-frame/PageFrame.vue', () => ({ default: { template: '<slot />' } }))
vi.mock('@/components/ui/CronPresetInput.vue', () => ({ default: () => null }))
vi.mock('@/components/business/settings/AccountPlaybackStatus.vue', () => ({ default: () => null }))
vi.mock('@/components/business/organize/ManualOrganizeDrawer.vue', () => ({ default: () => null }))
vi.mock('@/components/business/organize/ManualScrapeDialog.vue', () => ({ default: () => null }))
vi.mock('@/components/business/monitor/RedundantSection.vue', () => ({ default: () => null }))
vi.mock('@/components/business/organize/ThoroughDeleteDialog.vue', () => ({ default: () => null }))
vi.mock('@/components/business/monitor/OrganizeRunDrawer.vue', () => ({ default: () => null }))
vi.mock('@/components/business/drama/DramaTaskLauncher.vue', () => ({ default: () => null }))
vi.mock('@/components/business/drama/TaskExecutionLogDialog.vue', () => ({ default: () => null }))
vi.mock('@/components/business/drama/ResourceSearchDialog.vue', () => ({ default: () => null }))
vi.mock('@/components/business/drama/DramaSchedulerModal.vue', () => ({ default: () => null }))
vi.mock('@/components/business/drama/OfflineAdFilterModal.vue', () => ({ default: () => null }))

const settle = () => new Promise(resolve => setImmediate(resolve))
const nodes = (tag: string) => [...root.all(), ...body.all()].filter(n => n.tag === tag)
const button = (label: string) => nodes('button').find(n => n.content.trim() === label)!
async function click(label: string) {
  const node = button(label)
  expect(node, label).toBeDefined()
  expect(node.props.disabled).toBeFalsy()
  node.props.onClick({ stopPropagation() {} })
  await settle()
}

let app: ReturnType<typeof renderer.createApp>
async function mount(component: Component, props = {}, path = '/') {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component }] })
  await router.push(path)
  app = renderer.createApp(component, props)
  app.use(router).use(VueQueryPlugin)
  const state = app.mount(root).$.setupState as Record<string, any>
  await settle()
  return state
}

beforeEach(() => {
  get.mockResolvedValue({ data: [] })
  vi.stubGlobal('window', Object.assign(new EventTarget(), { requestAnimationFrame: vi.fn(), cancelAnimationFrame: vi.fn() }))
  vi.stubGlobal('document', Object.assign(new EventTarget(), { body: { style: {} } }))
  vi.stubGlobal('Document', ElementNode)
  vi.stubGlobal('ShadowRoot', ElementNode)
  Object.assign(ElementNode.prototype, { querySelectorAll: () => [], focus: vi.fn() })
  Object.defineProperty(ElementNode.prototype, 'style', { configurable: true, get: () => ({}) })
})
afterEach(() => {
  app?.unmount()
  for (const key of ['querySelectorAll', 'focus', 'style']) Reflect.deleteProperty(ElementNode.prototype, key)
  vi.unstubAllGlobals()
  vi.clearAllMocks()
})

it('R6-P2-08 配置变更只查询当前账号的配置操作，显示全部十条', async () => {
  const actions = ['create', ...Array(8).fill('update'), 'set_status', 'probe', 'sign_in']
  get.mockImplementation(async (url, options) => {
    if (url !== '/operation-logs') return { data: [] }
    const filters = options.params.action.split(',')
    const items = actions.filter(action => filters.includes(action)).map((action, id) => ({ id, action, status: 'success' }))
    return { data: { items, total: items.length } }
  })
  const state = await mount(Accounts)
  await state.openDiagLogs({ id: 30, name: '115', drive_type: '115' }, 'config')
  expect(get).toHaveBeenCalledWith('/operation-logs', { params: {
    module: 'drive_account', target_id: '30', action: 'create,update,set_status,set_default,delete', page: 1, page_size: 30,
  } })
  expect(state.diagDialog.logs).toHaveLength(10)
  expect(body.content).toContain('共 10 条')
})

it('切回全部模块时清除原来的操作筛选，保留状态筛选', async () => {
  get.mockResolvedValue({ data: { items: [], modules: ['drive_account'], total: 0, running_count: 0 } })
  const state = await mount(Logs, {}, '/?module=drive_account&action=update&status=failed')
  expect(state.logFilters.action).toBe('update')
  const select = nodes('select').find(node => node.content.includes('全部模块'))!
  for (const option of select.options) option.selected = option.value === ''
  select.dispatchEvent(new Event('change'))
  select.props.onChange()
  await settle()
  expect(state.route.query).toEqual({ status: 'failed' })
  const calls = get.mock.calls.filter(([path]) => path === '/operation-logs')
  expect(calls.at(-1)?.[1].params).toMatchObject({ module: undefined, action: undefined, status: 'failed' })
})

// 浏览器会在触发 click 前翻转 checked。测试宿主把 Vue 写入的属性保存在 props 中。
async function selectRange() {
  const boxes = nodes('input').filter(n => n.props.type === 'checkbox' && n.props.onClick)
  expect(boxes).toHaveLength(3)
  for (const index of [0, 2, 1]) {
    const node = boxes[index]
    node.checked = !node.props.checked
    node.props.onClick({ target: node, shiftKey: index !== 0, stopPropagation() {} })
    await nextTick()
    expect(node.checked).toBe(node.props.checked)
  }
  expect(boxes.map(n => n.props.checked)).toEqual([true, true, true])
  expect(root.content).toContain('已选 3 项')
}

it('R7-P2-01 整理记录重复连选后，勾选、行高亮和批量忽略一致', async () => {
  await mount(Records)
  await selectRange()
  expect(nodes('article').filter(n => n.props.class.includes('ring-1'))).toHaveLength(3)
  await click('标记已忽略 (3)')
  expect(ignore).toHaveBeenCalledWith(['a', 'b', 'c'])
})

it.each(['卡片', '列表'])('R7-P2-01 追剧%s重复连选后，勾选和批量操作一致', async view => {
  get.mockImplementation(async url => ({ data: url === '/tasks' ? [1, 2, 3].map(id => ({
    id, taskname: '追剧' + id, enabled: id !== 2, savepath: '/', shareurl: '', executions: [],
  })) : [] }))
  await mount(Tasks)
  await click(view)
  await click('批量管理')
  await selectRange()
  const highlighted = view === '卡片'
    ? nodes('article').filter(n => n.props.class.includes('ring-2'))
    : nodes('div').filter(n => n.props.class?.includes('bg-[hsl(var(--primary)/0.07)]'))
  expect(highlighted).toHaveLength(3)
  expect(button('批量删除 (3)')).toBeDefined()
  await click('批量暂停')
  expect(batch).toHaveBeenCalledWith('pause', expect.arrayContaining([1, 2, 3]))
})

function unloadBlocked() {
  const event = new Event('beforeunload', { cancelable: true })
  Object.defineProperty(event, 'returnValue', { writable: true })
  window.dispatchEvent(event)
  return event.defaultPrevented
}

async function openAgentSettings() {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/', component: { render: () => null } }, { path: '/agent', component: Agent },
  ] })
  await router.push('/')
  await router.push('/agent')
  app = renderer.createApp({ render: () => h(RouterView) })
  app.use(router).mount(root)
  await settle()
  await click('API 设置')
  return router
}

it('R7-P2-02 切到能力后，后退、跳转和刷新仍保护草稿，取消保留原值，保存后可以离开', async () => {
  const router = await openAgentSettings()
  expect(unloadBlocked()).toBe(false)
  const steps = () => nodes('input').find(n => n.props.max === '15')!
  const prompt = () => nodes('textarea').find(n => n.props.rows === '2')!
  steps().props.onInput({ target: { value: '11' } })
  prompt().value = '先问我再改名'
  prompt().dispatchEvent(new Event('input'))
  await click('能力 (0)')
  expect(unloadBlocked()).toBe(true)
  router.back()
  await settle()
  expect(confirm).toHaveBeenCalledOnce()
  await router.push('/')
  expect(confirm).toHaveBeenCalledTimes(2)
  expect(router.currentRoute.value.path).toBe('/agent')
  await click('API 设置')
  expect(steps().value).toBe(11)
  expect(prompt().value).toBe('先问我再改名')
  await click('保存配置')
  expect(unloadBlocked()).toBe(false)
  await router.push('/')
  expect(router.currentRoute.value.path).toBe('/')
  expect(confirm).toHaveBeenCalledTimes(2)
})

it('R7-P2-02 确认放弃后离开，刷新不再提示', async () => {
  const router = await openAgentSettings()
  nodes('input').find(n => n.props.max === '15')!.props.onInput({ target: { value: '12' } })
  expect(unloadBlocked()).toBe(true)
  confirm.mockResolvedValueOnce(true)
  await router.push('/')
  expect(confirm).toHaveBeenCalledOnce()
  expect(router.currentRoute.value.path).toBe('/')
  expect(unloadBlocked()).toBe(false)
})

const editTask = {
  id: 1, name: '备份', enabled: true, mode: 'one_way', strategy: {},
  source: { type: 'local', path: '/a' }, target: { type: 'local', path: '/b' },
}

it('R7-P2-03 点击背景、按 Esc 或关闭时可继续编辑，确认放弃后才关闭', async () => {
  const close = vi.fn()
  const state = await mount(SyncSheet, { open: true, editTask, onClose: close })
  expect(state.isDirty).toBe(false)
  const backdrop = body.all().find(n => n.props.class?.includes('modal-backdrop'))!
  const outside = () => backdrop.props.onClick({ target: backdrop, currentTarget: backdrop })
  state.name = '新名称'
  state.targetPath = '/新目录'
  await nextTick()
  outside()
  await settle()
  window.dispatchEvent(Object.assign(new Event('keydown'), { key: 'Escape' }))
  await settle()
  nodes('button').find(n => n.props['aria-label'] === '关闭')!.props.onClick()
  await settle()
  expect(confirm).toHaveBeenCalledTimes(3)
  expect(close).not.toHaveBeenCalled()
  expect(state.name).toBe('新名称')
  expect(state.targetPath).toBe('/新目录')
  confirm.mockResolvedValueOnce(true)
  outside()
  await settle()
  expect(close).toHaveBeenCalledOnce()
})

it('R7-P2-03 新建任务改回原值后直接关闭', async () => {
  const close = vi.fn()
  const state = await mount(SyncSheet, { open: true, onClose: close })
  state.overwrite = true
  expect(state.isDirty).toBe(true)
  state.overwrite = false
  await click('取消')
  expect(confirm).not.toHaveBeenCalled()
  expect(close).toHaveBeenCalledOnce()
})

it.each(['local', 'openlist'])('R7-P2-04 %s 拦截相同、上下级目录，允许同级目录', async type => {
  const editing = type === 'local'
  const state = await mount(SyncSheet, { open: true, editTask: editing ? editTask : null })
  const submit = () => button(editing ? '保存修改' : '创建任务')
  Object.assign(state, { name: '备份', sourceType: type, targetType: type })
  const invalid = [['/a', '/a/'], ['a', 'a/b'], ['/a//b', '/a'], ['/', '/sub'], ['/a/../b', '/b']]
  if (editing) invalid.push(['C:\\Media', 'c:/media/sub'])
  else invalid.push(['/Media/Movies', '/media/movies/Sub'])
  for (const [sourcePath, targetPath] of invalid) {
    Object.assign(state, { sourcePath, targetPath })
    await nextTick()
    expect(body.content).toContain('源目录与目标目录不能相同或互相包含，请修改路径')
    expect(submit().props.disabled).toBe(true)
    state.handleSubmit()
  }
  expect(mutate).not.toHaveBeenCalled()
  Object.assign(state, { sourcePath: '/a', targetPath: '/ab' })
  await nextTick()
  expect(submit().props.disabled).toBe(false)
  state.targetPath = '/b'
  await nextTick()
  await click(submit().content.trim())
  expect(mutate).toHaveBeenCalledOnce()
  Object.assign(state, { sourceType: 'local', targetType: 'openlist', targetPath: '/a' })
  await nextTick()
  expect(submit().props.disabled).toBe(false)
})

it.each(['创建任务', '保存修改'])('R9-P2-01 %s时只拦截同一网盘账号下重叠的目录', async label => {
  const accounts = [1, 2].map(id => ({ id, name: '网盘' + id, drive_type: '115', enabled: true }))
  get.mockImplementation(async url => ({ data: url === '/drive-accounts' ? accounts : [] }))
  const source = { type: 'netdisk', account_id: 1, path: '/a' }
  const task = { ...editTask, source, target: { ...source, path: '/a/b' } }
  const editing = label === '保存修改'
  const state = await mount(SyncSheet, { open: true, editTask: editing ? task : null })
  if (editing) {
    expect(button(label).props.disabled).toBe(true)
    expect(body.content).toContain('同一网盘账号下')
  } else {
    expect(body.content).not.toContain('同一网盘账号下')
    Object.assign(state, { name: '备份', sourceAccountId: 1, targetAccountId: 1 })
  }
  for (const [sourcePath, targetPath] of [
    ['a', 'a'], ['a', 'a/b'], ['a/b', 'a'], ['/', '/sub'], ['/sub', '/'],
    ['/Media/Movies', '/media/movies'], ['/Media/Movies', '/media/movies/Sub'],
    ['//a///b/', '/a/b//c/'], ['/a/./b', '/a/x/../b'], ['\\a\\b', '/a'],
  ]) {
    Object.assign(state, { sourcePath, targetPath })
    await nextTick()
    expect(body.content).toContain('同一网盘账号下，源目录与目标目录不能相同或互相包含')
    expect(button(label).props.disabled).toBe(true)
    state.handleSubmit()
  }
  expect(mutate).not.toHaveBeenCalled()
  for (const [targetAccountId, targetPath] of [[1, '/b'], [1, '/ab'], [2, '/a'], [2, '/a/b']] as const) {
    Object.assign(state, { sourcePath: '/a', targetPath, targetAccountId })
    await nextTick()
    expect(body.content).not.toContain('同一网盘账号下')
    expect(button(label).props.disabled).toBe(false)
  }
  await click(label)
  expect(mutate).toHaveBeenCalledOnce()
})

it('R9-UX-01 进入文件夹后说明筛选隐藏的数量，清空后立即显示文件', async () => {
  const folder = { name: 'qa_test', path: '/qa_test', is_dir: true }
  const items = ['电影.mkv', '字幕.srt'].map(name => ({ name, path: folder.path + '/' + name, is_dir: false }))
  browse.mockResolvedValueOnce({ path: '/', items: [folder] }).mockResolvedValueOnce({ path: folder.path, items })
  const state = await mount(FileManager)
  const input = state.searchInputRef as ElementNode
  input.value = '*qa_test*'
  input.dispatchEvent(new Event('input'))
  await nextTick()
  nodes('button').find(n => n.content.includes(folder.name))!.props.onClick({ detail: 1 })
  await settle()
  expect(root.content).toContain('当前关键词筛选下没有匹配项（共 2 项已被筛选隐藏）')
  expect(root.content).not.toContain('外部客户端')
  await click('清空筛选')
  expect(input.value).toBe('')
  expect(state.currentPath).toBe(folder.path)
  expect(button('清空筛选')).toBeUndefined()
  for (const item of items) expect(root.content).toContain(item.name)
  expect(browse).toHaveBeenCalledTimes(2)
})

it('R9-UX-01 空目录和全盘搜索无结果时不会显示错误的隐藏数量', async () => {
  browse.mockResolvedValueOnce({ path: '/', items: [] })
  const state = await mount(FileManager)
  expect(root.content).toContain('当前目录为空')
  expect(button('清空筛选')).toBeUndefined()
  state.instantFilter = '山海'
  await nextTick()
  expect(root.content).not.toContain('项已被筛选隐藏')
  await click('清空筛选')
  Object.assign(state, { instantFilter: '山海', entries: [{ name: '电影' }], deepSearchMode: true })
  await nextTick()
  expect(root.content).not.toContain('项已被筛选隐藏')
  expect(button('清空筛选')).toBeUndefined()
})

it.each(['', '山海'])('R7-P2-05 TMDB 榜单或搜索「%s」最多浏览 500 页', async initialQuery => {
  const state = await mount(Discover, { initialQuery }, '/?tab=tmdb')
  expect(root.content).toContain('第 1 / 500 页')
  const page = initialQuery ? 'searchPage' : 'tmdbDiscoverPage'
  state[page] = 499
  await nextTick()
  await click('下一页')
  expect(root.content).toContain('第 500 / 500 页')
  expect(button('下一页').props.disabled).toBe(true)
  state.tmdbNextPage()
  expect(state[page]).toBe(500)
  state.activeTmdbData.total_pages = 12
  state[page] = 1
  await nextTick()
  expect(root.content).toContain('第 1 / 12 页')
})

async function mountSyncPage() {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/', component: { render: () => null } }, { path: '/sync', component: SyncPage },
  ] })
  await router.push('/')
  await router.push('/sync')
  app = renderer.createApp({ render: () => h(RouterView) })
  app.use(router).use(VueQueryPlugin).mount(root)
  await settle()
  return router
}

it('R8-PRE-01 后退时继续编辑保留草稿，确认放弃后前往原定页面', async () => {
  const router = await mountSyncPage()
  await click('创建第一个任务')
  expect(unloadBlocked()).toBe(false)
  const field = (placeholder: string) => nodes('input').find(n => n.props.placeholder === placeholder)!
  field('输入任务名称').props.onInput({ target: { value: '周末备份' } })
  field('输入源路径').props.onInput({ target: { value: '/相册' } })
  await nextTick()
  expect(unloadBlocked()).toBe(true)
  router.back()
  await settle()
  expect(confirm).toHaveBeenCalledWith(expect.objectContaining({
    title: '放弃未保存的新建同步配置？', cancelText: '继续编辑', confirmText: '放弃并离开', variant: 'destructive',
  }))
  expect(router.currentRoute.value.path).toBe('/sync')
  expect(field('输入任务名称').value).toBe('周末备份')
  expect(field('输入源路径').value).toBe('/相册')
  expect(unloadBlocked()).toBe(true)
  confirm.mockResolvedValueOnce(true)
  await router.push('/?from=sync#recent')
  expect(router.currentRoute.value.fullPath).toBe('/?from=sync#recent')
  expect(confirm).toHaveBeenCalledTimes(2)
  expect(unloadBlocked()).toBe(false)
})

it('R8-PRE-01 后退等待用户确认，放弃后返回上一页', async () => {
  const router = await mountSyncPage()
  await click('创建第一个任务')
  nodes('input').find(n => n.props.placeholder === '输入任务名称')!.props.onInput({ target: { value: '备份' } })
  let decide!: (discard: boolean) => void
  confirm.mockImplementationOnce(() => new Promise<boolean>(resolve => { decide = resolve }))
  router.back()
  await settle()
  expect(router.currentRoute.value.path).toBe('/sync')
  expect(unloadBlocked()).toBe(true)
  decide(true)
  await settle()
  expect(router.currentRoute.value.path).toBe('/')
  expect(unloadBlocked()).toBe(false)
})

it('R8-PRE-01 表单关闭后刷新不再提示，重新打开时已清空', async () => {
  await mountSyncPage()
  await click('创建第一个任务')
  const name = () => nodes('input').find(n => n.props.placeholder === '输入任务名称')!
  name().props.onInput({ target: { value: '备份' } })
  expect(unloadBlocked()).toBe(true)
  confirm.mockResolvedValueOnce(true)
  await click('取消')
  expect(unloadBlocked()).toBe(false)
  await click('创建第一个任务')
  expect(name().value).toBe('')
  expect(unloadBlocked()).toBe(false)
})

it.each([false, true])('R8-PRE-01 未修改时直接离开，已打开表单 %s', async open => {
  const router = await mountSyncPage()
  if (open) await click('创建第一个任务')
  router.back()
  await settle()
  expect(router.currentRoute.value.path).toBe('/')
  expect(confirm).not.toHaveBeenCalled()
  expect(unloadBlocked()).toBe(false)
})

it.each([['山海', 1], ['无匹配', 2]])('R8-PRE-02 搜索「%s」后，删除清单仍与提交的勾选项一致', async (keyword, hidden) => {
  get.mockImplementation(async url => ({ data: url === '/tasks' ? ['山海', '星河', '远方'].map((taskname, id) => ({
    id: id + 1, taskname, enabled: true, savepath: '/', shareurl: '', executions: [],
  })) : [] }))
  const state = await mount(Tasks)
  await click('批量管理')
  state.replaceSelection([2, 1])
  state.searchQuery = keyword
  await nextTick()
  await click('批量删除 (2)')
  const dialog = nodes('dialog')[0]
  expect(dialog.content).toContain('确认批量删除 2 个追剧任务')
  expect(dialog.content).toContain('山海')
  expect(dialog.content).toContain('星河')
  expect(dialog.content).not.toContain('远方')
  expect(dialog.content.match(/当前筛选外/g)).toHaveLength(hidden)
  expect(dialog.content).toContain(`其中 ${hidden} 项不在当前筛选结果中，也会一并删除`)
  await click('确认删除 (2)')
  expect(batch).toHaveBeenCalledWith('delete', [2, 1])
})

it('R8-PRE-02 已勾选的任务不在列表时仍显示编号', async () => {
  const state = await mount(Tasks)
  await click('批量管理')
  state.replaceSelection([42])
  await nextTick()
  await click('批量删除 (1)')
  expect(nodes('dialog')[0].content).toContain('任务 #42')
  expect(nodes('dialog')[0].content).toContain('当前列表外')
})

async function mountDiscover(path: string) {
  const media = await vi.importActual<typeof import('@/hooks/queries/media')>('@/hooks/queries/media')
  vi.mocked(useTmdbDiscoverQuery).mockImplementationOnce(media.useTmdbDiscoverQuery)
  return mount(Discover, {}, path)
}

const discoverRequests = () => get.mock.calls
  .filter(([url]) => url === '/media/tmdb/discover')
  .map(([, options]) => options.params)

it('R8-PRE-03 电影和剧集互切时只保留通用类型，刷新后恢复榜单和筛选', async () => {
  const state = await mountDiscover('/?tab=tmdb')
  await click('筛选')
  await click('动作')
  await click('喜剧')
  await click('热门剧集')
  expect(discoverRequests().at(-1)).toMatchObject({ type: 'tv', genres: '35' })
  expect(state.route.query).toEqual({ tab: 'tmdb', preset: 'tv_popular', g: '35' })
  const path = state.route.fullPath
  app.unmount()
  const restored = await mountDiscover(path)
  expect(button('热门剧集').props.class).toContain('filter-pill--active')
  expect(restored.tmdbFilters.genres).toEqual([35])
  restored.filterOpen = true
  await nextTick()
  await click('动作冒险')
  await click('热门电影')
  expect(discoverRequests().at(-1)).toMatchObject({ type: 'movie', genres: '35' })
  expect(restored.route.query).toEqual({ tab: 'tmdb', g: '35' })
  await click('喜剧')
  await click('动作')
  await click('热门剧集')
  expect(restored.activeFilterCount).toBe(0)
  expect(restored.route.query).toEqual({ tab: 'tmdb', preset: 'tv_popular' })
  expect(discoverRequests().at(-1)).not.toHaveProperty('genres')
  for (const { type, genres } of discoverRequests()) {
    expect(genres?.split(',') ?? []).not.toContain(type === 'tv' ? '28' : '10759')
  }
})

it('R8-PRE-03 打开旧链接时首次请求和网址都去掉不适用的类型', async () => {
  const state = await mountDiscover('/?tab=tmdb&preset=tv_popular&g=28,16&lang=zh')
  expect(discoverRequests()[0]).toMatchObject({ type: 'tv', genres: '16', language: 'zh' })
  expect(state.route.query).toEqual({ tab: 'tmdb', preset: 'tv_popular', g: '16', lang: 'zh' })
})
