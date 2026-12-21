import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { h, nextTick, ref, type Component } from 'vue'
import { createMemoryHistory, createRouter, RouterView } from 'vue-router'
import { VueQueryPlugin } from '@tanstack/vue-query'
import { body, ElementNode, renderer, root } from '@/components/business/settings/dl302/__tests__/workbenchHost'
import GlobalConfirmDialog from '@/components/common/GlobalConfirmDialog.vue'
import { useConfirmDialogState } from '@/composables/useConfirmDialog'
import Subscriptions from '@/pages/SubscriptionsHubPage.vue'
import Directories from '@/pages/OrganizeDirectoriesPage.vue'
import Tasks from '@/pages/TasksPage.vue'
import Logs from '@/pages/OperationLogsPage.vue'
import EdgeNodeDialog from '@/components/business/settings/dl302/EdgeNodeDialog.vue'
import DriveAccountSheet from '@/components/business/settings/DriveAccountSheet.vue'
import TaskSheet from '@/components/business/drama/CreateTaskSheet.vue'

vi.mock('vue', async original => ({
  ...await original<typeof import('vue')>(),
  createStaticVNode: (html: string) => h('span', html),
  defineAsyncComponent: () => () => null,
  Transition: { inheritAttrs: false, setup: (_, { slots }) => () => slots.default?.() },
}))
vi.mock('@/api/http', () => ({ http: { get: async (path: string) => {
  if (path === '/monitor-organize/sources') return { data: [{ id: 1, dir_path: '/待整理' }] }
  if (path === '/monitor-organize/tasks') return { data: [{ id: 1, name: '原目录', enabled: true, source_id: 1, target_root: '/媒体库' }] }
  return { data: [] }
} } }))
vi.mock('@/api/opsCenter', async original => ({
  ...await original<typeof import('@/api/opsCenter')>(),
  fetchKeywordSubs: async () => [{ id: 1, name: '原订阅', keywords: ['山海'], quality: [], last_matches: [], enabled: true }],
  fetchOperationLogs: async () => ({ items: [{ id: 1, status: 'success' }], total: 60, modules: [] }),
  fetchOperationLogsSummary: async () => null,
  fetchRunningOperations: async () => ({ items: [] }),
}))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ permissions: ['task:read', 'task:write'] }) }))
vi.mock('@/composables/useLicensePolicy', () => ({ useLicensePolicy: () => ({ status: ref(null), isPro: ref(true) }) }))
vi.mock('@/composables/useUiPreferences', () => ({
  useUiPreferences: () => ({ prefs: {}, syncedFromServer: ref(false), patchPrefs: vi.fn() }),
}))
vi.mock('@/composables/useDriveTopologyMode', () => ({ useDriveTopologyMode: () => ({ isReady: ref(false) }) }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }) }))
vi.mock('@/components/ui/button', () => ({ Button: 'button' }))
vi.mock('@/components/ui/toggle-switch', () => ({ ToggleSwitch: 'button' }))
vi.mock('@/components/ui/page-header/PageHeader.vue', () => ({ default: { inheritAttrs: false, template: '<slot name="actions" />' } }))
vi.mock('@/components/ui/page-frame/PageFrame.vue', () => ({ default: { template: '<slot />' } }))
vi.mock('@/components/ui/alert-dialog', () => ({ AlertDialog: () => null }))
vi.mock('@/components/business/settings/SubreqSection.vue', () => ({ default: () => null }))
vi.mock('@/components/business/monitor/OrganizeRunDrawer.vue', () => ({ default: () => null }))
vi.mock('@/components/business/drama/TaskExecutionLogDialog.vue', () => ({ default: () => null }))
vi.mock('@/components/business/drama/ResourceSearchDialog.vue', () => ({ default: () => null }))
vi.mock('@/components/business/drama/SharePreviewDialog.vue', () => ({ default: () => null }))
vi.mock('@/components/business/drama/DramaSchedulerModal.vue', () => ({ default: () => null }))
vi.mock('@/components/business/drama/OfflineAdFilterModal.vue', () => ({ default: () => null }))
vi.mock('@/components/business/common/StreamLogDialog.vue', () => ({ default: () => null }))

const settle = () => new Promise(resolve => setImmediate(resolve))
const nodes = (tag: string) => [...root.all(), ...body.all()].filter(n => n.tag === tag)
const button = (label: string) => nodes('button').find(n => n.content.trim() === label)
const field = (placeholder: string) => body.all().find(n => n.props.placeholder === placeholder)!

async function click(label: string) {
  const node = button(label) ?? nodes('button').find(n => n.content.trim().startsWith(label))
  expect(node, label).toBeDefined()
  expect(node!.props.disabled).toBeFalsy()
  node!.props.onClick({ stopPropagation() {} })
  await settle()
}

async function fill(placeholder: string, value: string) {
  const node = field(placeholder)
  expect(node, placeholder).toBeDefined()
  node.value = value
  if (node.tag === 'textarea') node.dispatchEvent(new Event('input'))
  else node.props.onInput({ target: node })
  await nextTick()
}

function unloadBlocked() {
  const event = new Event('beforeunload', { cancelable: true })
  Object.defineProperty(event, 'returnValue', { writable: true })
  window.dispatchEvent(event)
  return event.defaultPrevented
}

let app: ReturnType<typeof renderer.createApp>
async function mount(path: string, component: Component, props = {}) {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/logs', component: path === '/logs' ? Logs : { render: () => null } },
    { path: '/settings', component: { render: () => null } },
    ...(path === '/logs' ? [] : [{ path, component, props }]),
  ] })
  await router.push('/logs')
  if (path !== '/logs') await router.push(path)
  app = renderer.createApp({ render: () => [h(RouterView), h(GlobalConfirmDialog)] })
  app.use(router).use(VueQueryPlugin).mount(root)
  await settle()
  expect(unloadBlocked()).toBe(false)
  return router
}

beforeEach(() => {
  vi.stubGlobal('window', Object.assign(new EventTarget(), {
    requestAnimationFrame: vi.fn(), cancelAnimationFrame: vi.fn(), location: { origin: 'https://example.com' },
  }))
  vi.stubGlobal('document', Object.assign(new EventTarget(), { body: { style: {} } }))
  vi.stubGlobal('Document', ElementNode)
  vi.stubGlobal('ShadowRoot', ElementNode)
  Object.assign(ElementNode.prototype, { querySelectorAll: () => [], focus: vi.fn() })
  Object.defineProperty(ElementNode.prototype, 'style', { configurable: true, get: () => ({}) })
})
afterEach(() => {
  const dialog = useConfirmDialogState()
  if (dialog.state.open) dialog.cancelAction()
  app?.unmount()
  for (const key of ['querySelectorAll', 'focus', 'style']) Reflect.deleteProperty(ElementNode.prototype, key)
  vi.unstubAllGlobals()
})

const cases = [
  {
    path: '/subscriptions', component: Subscriptions, open: '新建订阅', tab: '关键词搜源',
    fields: [
      ['如：4K 高分剧集', '每周新剧'], ['如：沙丘, 三体', '山海\n长安\n三体'],
      ['抢先版, TC', '花絮,预告'], ['4K, 2160p', '高清'],
    ],
  },
  {
    path: '/organize/directories', component: Directories, open: '新建监控目录',
    fields: [['例如：夸克 待整理 → 媒体库', '追剧整理'], ['例如：/媒体库/待整理', '/新剧'], ['例如：/媒体库', '/归档']],
  },
  {
    path: '/tasks', component: Tasks, open: '新建追剧任务',
    fields: [
      ['逗号/换行分隔，示例：彩蛋, 预告, 花絮', '片头\n片尾\n花絮'],
      ['网盘保存路径，如 /转存目录/作品名(年份)', '/追剧/山海'], ['留空不限，如 32', '12'], ['季(可选)', '2'],
    ],
  },
]

it.each(cases)('$path 连续后退两次并继续编辑，所有输入保持原样，确认放弃后回到日志', async ({ path, component, open, tab, fields }) => {
  const router = await mount(path, component)
  await click(open)
  if (tab) await click(tab)
  for (const [name, value] of fields) await fill(name, value)
  for (let attempt = 0; attempt < 2; attempt++) {
    expect(unloadBlocked()).toBe(true)
    router.back()
    await settle()
    expect(button('放弃并离开')).toBeDefined()
    await click('继续编辑')
    expect(router.currentRoute.value.path).toBe(path)
    for (const [name, value] of fields) expect(String(field(name).value)).toBe(value)
  }
  router.back()
  await settle()
  await click('放弃并离开')
  expect(router.currentRoute.value.path).toBe('/logs')
  expect(body.content).toBe('')
  expect(unloadBlocked()).toBe(false)
})

it.each(cases)('$path 未编辑或单独改动每个字段后恢复原值，直接后退', async ({ path, component, open, tab, fields }) => {
  const router = await mount(path, component)
  await click(open)
  if (tab) await click(tab)
  expect(unloadBlocked()).toBe(false)
  for (const [name, value] of fields) {
    const original = field(name).value
    await fill(name, value)
    expect(unloadBlocked(), name).toBe(true)
    await fill(name, original)
    expect(unloadBlocked(), name).toBe(false)
  }
  router.back()
  await settle()
  expect(router.currentRoute.value.path).toBe('/logs')
  expect(button('放弃并离开')).toBeUndefined()
})

it.each(cases)('$path 未填写直接后退，关闭放弃后也能直接离开', async ({ path, component, open, fields }) => {
  const router = await mount(path, component)
  await click(open)
  router.back()
  await settle()
  expect(router.currentRoute.value.path).toBe('/logs')
  await router.push(path)
  await settle()
  await click(open)
  const name = path === '/subscriptions' ? '例如：我的豆瓣想看' : fields[0][0]
  await fill(name, '临时内容')
  await click('取消')
  await click('放弃并关闭')
  expect(field(name)).toBeUndefined()
  expect(unloadBlocked()).toBe(false)
  router.back()
  await settle()
  expect(router.currentRoute.value.path).toBe('/logs')
})

it('切换订阅来源后仍保护之前填过的内容，离开时保留目标地址', async () => {
  const router = await mount('/subscriptions', Subscriptions)
  await click('新建订阅')
  await fill('例如：我的豆瓣想看', '收藏')
  await click('关键词搜源')
  const navigation = router.push('/settings?section=engines&sub=search')
  await settle()
  await click('放弃并离开')
  await navigation
  expect(router.currentRoute.value.fullPath).toBe('/settings?section=engines&sub=search')
  expect(unloadBlocked()).toBe(false)
})

it('追剧任务仅改画质、搜源方式或隐藏的链接也会提醒，恢复原值后不提醒', async () => {
  await mount('/tasks', Tasks)
  await click('新建追剧任务')
  await click('画质策略覆盖')
  expect(unloadBlocked()).toBe(false)
  await click('关闭画质策略')
  expect(unloadBlocked()).toBe(true)
  await click('跟随全局（默认）')
  expect(unloadBlocked()).toBe(false)
  await click('自定义链接（按序转存）')
  expect(unloadBlocked()).toBe(true)
  const link = '粘贴任意网盘分享链接或官方完整分享文案...'
  await fill(link, '待补充')
  await click('全自动托管')
  expect(unloadBlocked()).toBe(true)
  await click('自定义链接（按序转存）')
  await fill(link, '')
  await click('全自动托管')
  expect(unloadBlocked()).toBe(false)
})

it('追剧任务点击遮罩、按退出键和点击关闭都可继续编辑，放弃后重新打开为空', async () => {
  await mount('/tasks', Tasks)
  await click('新建追剧任务')
  const [name, value] = cases[2].fields[0]
  await fill(name, value)
  const backdrop = nodes('div').find(n => n.props.class?.includes('modal-backdrop'))!
  for (const close of [
    () => backdrop.props.onClick({ target: backdrop, currentTarget: backdrop }),
    () => window.dispatchEvent(Object.assign(new Event('keydown'), { key: 'Escape' })),
    () => nodes('button').find(n => n.props['aria-label'] === '关闭')!.props.onClick(),
  ]) {
    close()
    await settle()
    await click('继续编辑')
    expect(field(name).value).toBe(value)
  }
  await click('取消')
  await click('放弃并关闭')
  expect(unloadBlocked()).toBe(false)
  await click('新建追剧任务')
  expect(field(name).value).toBe('')
})

it.each([
  { path: '/subscriptions', component: Subscriptions, open: '编辑', name: '订阅名称', original: '原订阅' },
  { path: '/organize/directories', component: Directories, open: '编辑', name: '例如：夸克 待整理 → 媒体库', original: '原目录' },
  { path: '/tasks', component: TaskSheet, props: { open: true, editTask: { id: 1, taskname: '原剧名', extra: {} } },
    name: '输入剧名或片名，关联 TMDB 后自动推荐保存路径', original: '原剧名' },
  { path: '/drives', component: DriveAccountSheet, props: { open: true, driveTypes: [{ code: 'quark', config_fields: [] }],
    editAccount: { id: 1, name: '原账号', drive_type: 'quark', enabled: true, config: {} } },
    name: '例如：夸克主账号', original: '原账号' },
  { path: '/drives/routing', component: EdgeNodeDialog, props: { open: true, mode: 'edit', node: { name: '原节点' } },
    name: '例如：香港 BGP 节点 01 / 家庭旁路由网关', original: '原节点' },
])('$path 编辑时按打开时的值比较，取消离开后可以还原', async ({ path, component, open, props, name, original }) => {
  const router = await mount(path, component, props)
  if (open) await click(open)
  expect(field(name).value).toBe(original)
  expect(unloadBlocked()).toBe(false)
  await fill(name, '新名称')
  expect(unloadBlocked()).toBe(true)
  router.back()
  await settle()
  await click('继续编辑')
  expect(field(name).value).toBe('新名称')
  await fill(name, original)
  expect(unloadBlocked()).toBe(false)
  router.back()
  await settle()
  expect(router.currentRoute.value.path).toBe('/logs')
})

it('日志翻页按钮位于带底部留白的内容区，点击后进入第二页', async () => {
  await mount('/logs', Logs)
  const content = nodes('div').find(n => n.props.class?.split(' ').includes('pb-56'))
  expect(content?.all()).toContain(button('下一页'))
  await click('下一页')
  expect(root.content).toContain('第 2 页')
})
