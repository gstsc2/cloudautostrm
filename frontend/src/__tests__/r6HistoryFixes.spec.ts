import { afterEach, expect, it, vi } from 'vitest'
import * as Vue from 'vue'
import { compileScript, compileTemplate, parse } from 'vue/compiler-sfc'
import { VueQueryPlugin } from '@tanstack/vue-query'
import ts from 'typescript'
import { renderer, root } from '@/components/business/settings/dl302/__tests__/workbenchHost'
import Audit from '@/components/business/settings/AuditLogSection.vue'
import auditSource from '@/components/business/settings/AuditLogSection.vue?raw'
import Playback from '@/components/business/playback/PlaybackSessionsTab.vue'
import playbackSource from '@/components/business/playback/PlaybackSessionsTab.vue?raw'
import Calendar from '@/components/business/drama/DramaCalendar.vue'
import calendarSource from '@/components/business/drama/DramaCalendar.vue?raw'
import Accounts from '@/components/business/settings/DriveAccountsSection.vue'
import accountsSource from '@/components/business/settings/DriveAccountsSection.vue?raw'
import Dashboard from '@/components/business/drama/DramaDashboard.vue'
import dashboardSource from '@/components/business/drama/DramaDashboard.vue?raw'
import Logs from '@/pages/OperationLogsPage.vue'
import logsSource from '@/pages/OperationLogsPage.vue?raw'

const { get, error, dashboard } = vi.hoisted(() => ({ get: vi.fn(), error: vi.fn(), dashboard: vi.fn() }))
vi.mock('@/api/http', () => ({ http: { get } }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast: { error } }) }))
vi.mock('@/composables/useHomeDashboardData', () => ({ useHomeDashboardData: dashboard }))
vi.mock('@/composables/useUiPreferences', () => ({
  useUiPreferences: () => ({ prefs: {}, syncedFromServer: Vue.ref(false) }),
}))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ permissions: ['task:read', 'audit:read'] }) }))
vi.mock('vue-router', () => ({ useRoute: () => ({ query: {} }), useRouter: () => ({ replace: vi.fn() }) }))
vi.mock('vue', async importOriginal => ({
  ...await importOriginal<typeof Vue>(),
  defineAsyncComponent: () => () => null,
  Transition: { inheritAttrs: false, template: '<slot />' },
}))
vi.mock('@/components/ui/BaseModal.vue', () => ({
  default: { inheritAttrs: false, props: ['open'], template: '<div v-if="open"><slot /></div>' },
}))
vi.mock('@/components/ui/button', () => ({ Button: 'button' }))
vi.mock('@/components/ui/input', () => ({ Input: 'input' }))
vi.mock('@/components/ui/setting-card', () => ({ SettingCard: { template: '<section><slot /></section>' } }))
vi.mock('@/components/ui/page-frame/PageFrame.vue', () => ({ default: { template: '<slot />' } }))
vi.mock('@/components/ui/page-header/PageHeader.vue', () => ({ default: () => null }))
vi.mock('@/components/business/settings/SettingsSubRail.vue', () => ({ default: { inheritAttrs: false, template: '<slot />' } }))
vi.mock('@/components/business/organize/ManualOrganizeDrawer.vue', () => ({ default: () => null }))
vi.mock('@/components/business/settings/AccountPlaybackStatus.vue', () => ({ default: () => null }))
vi.mock('@/components/business/drive/DriveIcon.vue', () => ({ default: () => null }))
vi.mock('@/components/ui/card', () => ({ Card: 'section', CardContent: 'div' }))
vi.mock('@/components/ui/badge', () => ({ Badge: 'span' }))
vi.mock('@/components/ui/skeleton', () => ({ Skeleton: 'span' }))
vi.mock('@/components/ui/CronPresetInput.vue', () => ({ default: () => null }))
vi.mock('@/components/ui/alert-dialog', () => ({ AlertDialog: () => null }))

// Vitest supplies SSR components. Compile client templates (including TS event
// handlers) so the Node host can exercise the real buttons and form bindings.
const settle = () => new Promise(resolve => setImmediate(resolve))
let app: ReturnType<typeof renderer.createApp>
async function mount(component: Vue.Component, source: string, props = {}) {
  vi.stubGlobal('Document', class {})
  vi.stubGlobal('ShadowRoot', class {})
  const { descriptor } = parse(source)
  const { bindings } = compileScript(descriptor, { id: 'history' })
  const { code } = compileTemplate({
    id: 'history', filename: 'history.vue', source: descriptor.template!.content,
    compilerOptions: { mode: 'function', hoistStatic: false, bindingMetadata: bindings, expressionPlugins: ['typescript'] },
  })
  const render = new Function('Vue', ts.transpile(code, { target: ts.ScriptTarget.ES2022 }))(Vue)
  app = renderer.createApp({ ...component, render }, props)
  app.provide(Vue.ssrContextKey, {})
  app.use(VueQueryPlugin)
  app.mount(root)
  await settle()
}

async function click(label: string) {
  const button = root.all().find(n => n.tag === 'button' && (n.content.trim() === label || n.props.title === label))
  expect(button, label).toBeDefined()
  expect(button!.props.disabled).toBeFalsy()
  button!.props.onClick({ stopPropagation() {} })
  await settle()
}

afterEach(() => {
  app?.unmount()
  vi.unstubAllGlobals()
  vi.useRealTimers()
  vi.resetAllMocks()
})

const row = { id: 1, action: 'task.run', summary: '往期记录', success: true }

it('R6-P2-02 搜索失败后清空旧记录与总数，重试保留关键词', async () => {
  get.mockResolvedValueOnce({ data: { items: [row], total: 545 } })
    .mockRejectedValueOnce(new Error('Request failed with status code 500'))
    .mockResolvedValueOnce({ data: { items: [{ ...row, summary: '新记录' }], total: 1 } })
  await mount(Audit, auditSource)
  expect(root.content).toContain('往期记录')
  const input = root.all().find(n => n.tag === 'input')!
  input.props['onUpdate:modelValue']('新记录')
  input.props.onKeyup({ key: 'Enter' })
  await settle()
  expect(root.content).not.toMatch(/往期记录|545|暂无日志记录/)
  expect(root.content).toContain('共 0 条')
  expect(error).toHaveBeenCalledOnce()
  await click('重试')
  expect(get).toHaveBeenLastCalledWith('/audit-logs', {
    params: expect.objectContaining({ q: '新记录' }), headers: { 'X-Silent-Toast': '1' },
  })
  expect(root.content).toContain('新记录')
  expect(root.content).not.toContain('重试')
})

it('R6-P2-02 较早的请求迟到时不能覆盖新结果', async () => {
  let finish!: (value: unknown) => void
  get.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    .mockResolvedValueOnce({ data: { items: [], total: 0 } })
  await mount(Audit, auditSource)
  await click('失败')
  finish({ data: { items: [row], total: 545 } })
  await settle()
  expect(root.content).not.toContain('往期记录')
  expect(root.content).toContain('共 0 条')
})

it('R6-P2-02 旧请求的报错不会清空新记录或弹出错误提示', async () => {
  let reject!: (error: Error) => void
  get.mockReturnValueOnce(new Promise((_, fail) => { reject = fail }))
    .mockResolvedValueOnce({ data: { items: [row], total: 1 } })
  await mount(Audit, auditSource)
  await click('成功')
  reject(new Error('网络中断'))
  await settle()
  expect(root.content).toContain('往期记录')
  expect(root.content).not.toContain('重试')
  expect(error).not.toHaveBeenCalled()
})

it('R6-P2-05 优先采用服务端结果，兼容旧记录，跳过和失败分别查询', async () => {
  const skipped = [
    { ...row, success: false, summary: '无新增' },
    { ...row, id: 2, outcome: 'skipped', summary: '按计划略过' },
  ]
  const failed = { ...row, id: 3, success: false, summary: '跳过检查', error_message: '读取失败' }
  get.mockImplementation(async (_, { params }) => {
    const items = params.outcome === 'skipped' ? skipped : params.outcome === 'failed' ? [failed] : [...skipped, failed]
    return { data: { items, total: items.length } }
  })
  await mount(Audit, auditSource)
  const rows = () => root.all().filter(n => n.tag === 'li')
  expect(rows().map(n => n.content.includes('已跳过'))).toEqual([true, true, false])
  await click('已跳过')
  expect(get.mock.lastCall![1].params.outcome).toBe('skipped')
  expect(rows()).toHaveLength(2)
  await click('失败')
  expect(get.mock.lastCall![1].params.outcome).toBe('failed')
  expect(rows()).toHaveLength(1)
  expect(rows()[0].content).toContain('读取失败')
  await click('成功')
  expect(get.mock.lastCall![1].params).toMatchObject({ outcome: 'success', success: true })
})

it('R6-P2-03 播放会话可以翻页，切换异常或时间范围都回到第一页', async () => {
  get.mockImplementation(async (_, { params }) => ({
    data: { total: 157, items: [{ session_id: params.page, media_title: '影片' + params.page, resolve_ok: true }] },
  }))
  await mount(Playback, playbackSource)
  expect(root.content).toContain('共 157 条会话 · 第 1 / 4 页')
  await click('下一页')
  expect(get.mock.lastCall).toEqual(['/playback/sessions', { params: expect.objectContaining({ page: 2, page_size: 50, hours: 168 }) }])
  expect(root.content).toContain('影片2')
  await click('下一页')
  await click('下一页')
  expect(root.content).toContain('共 157 条会话 · 第 4 / 4 页')
  expect(root.all().find(n => n.content === '下一页')?.props.disabled).toBe(true)
  await click('上一页')
  expect(get.mock.lastCall![1].params.page).toBe(3)
  root.all().find(n => n.tag === 'input')!.props['onUpdate:modelValue'](true)
  await settle()
  expect(get.mock.lastCall![1].params).toMatchObject({ page: 1, only_errors: true })
  await click('下一页')
  root.all().find(n => n.tag === 'select')!.props['onUpdate:modelValue'](24)
  await settle()
  expect(get.mock.lastCall![1].params).toMatchObject({ page: 1, only_errors: true, hours: 24 })
})

it('R6-P2-07 今日数量与浏览范围无关，跨月清除旧选择，详情显示中文', async () => {
  vi.useFakeTimers({ toFake: ['Date'] })
  vi.setSystemTime(new Date(2026, 11, 20, 12))
  const task = { id: 1, task_type: 'drama', taskname: '山海', enabled: true, extra: { runweek: [7] },
    executions: [{ status: 'skipped', started_at: '2026-12-20T02:00:00Z' }] }
  get.mockResolvedValue({ data: [task, { ...task, id: 2, enabled: false }] })
  await mount(Calendar, calendarSource)
  expect(root.content).toContain('今日 1 部')
  await click('下一周期')
  expect(root.content).toContain('今日 1 部')
  await click('月视图')
  expect(root.content).toContain('今日 1 部')
  const day = root.all().find(n => n.tag === 'span' && n.content === '20')!
  day.parent!.parent!.props.onClick()
  await settle()
  expect(root.content).toContain('12月20日')
  await click('下一周期')
  expect(root.content).toContain('2027年1月')
  expect(root.content).not.toMatch(/12月20日|当天无更新/)
  expect(root.content).toContain('今日 1 部')
  await click('今天')
  await click('周视图')
  await click('山海（点击查看详情与立即追更）')
  expect(root.content).toContain('已跳过（无新增）')
  expect(root.content).not.toContain('skipped')
})

it.each([10, 31])('R6-P2-08 按配置操作查询，按服务端共 %i 条配置变更显示翻页按钮', async total => {
  get.mockImplementation(async (url, options) => {
    if (url === '/drive-accounts') return { data: [{ id: 9, name: '我的网盘', drive_type: 'quark', enabled: true }] }
    if (url === '/operation-logs') return { data: { items: [{ id: 1, action: 'update', status: 'success' }],
      total: options.params.action ? total : 48 } }
    return { data: [] }
  })
  await mount(Accounts, accountsSource)
  await click('更多')
  await click('日志')
  expect(root.content).toContain('共 48 条')
  await click('配置变更')
  const params = { module: 'drive_account', target_id: '9', page: 1, page_size: 30,
    action: 'create,update,set_status,set_default,delete' }
  expect(get.mock.lastCall).toEqual(['/operation-logs', { params }])
  expect(root.content).toContain(`共 ${total} 条`)
  if (total > 30) {
    await click('下一页')
    expect(get.mock.lastCall![1].params).toEqual({ ...params, page: 2 })
  } else {
    expect(root.content).not.toContain('下一页')
  }
  await click('签到')
  expect(get.mock.lastCall![1].params).toMatchObject({ action: 'sign_in', page: 1 })
})

it('UX-01 两种异常来源的预览保留原因并显示中文步骤', async () => {
  dashboard.mockReturnValue({
    ensureLoaded: vi.fn(), posterUrlForTask: () => '', dramaLoading: Vue.ref(false),
    dramaTasks: Vue.ref([{ id: 1, taskname: '山海', executions: [{ status: 'failed', message: '阶段=fetch_share_items: 分享已失效' }] }]),
    dramaOverview: Vue.ref({ recent_failures: [{ task_id: 2, status: 'failed', message: '阶段=subdir_sync: 目录不存在' }] }),
  })
  get.mockResolvedValue({ data: { items: [] } })
  await mount(Dashboard, dashboardSource, { section: 'activity' })
  expect(root.content).toContain('读取分享文件：分享已失效')
  expect(root.content).toContain('同步子目录：目录不存在')
  expect(root.content).not.toMatch(/阶段=|subdir_sync|fetch_share_items/)
})

it('UX-02 失败数量下方显示统计说明', async () => {
  const scope_detail = '已排除 6 条预期跳过或冷却记录'
  get.mockResolvedValue({ data: { items: [], modules: [], total: 5, by_status: { failed: 2 }, scope_detail } })
  await mount(Logs, logsSource)
  const tile = root.all().find(n => n.props.class === 'glass-tile' && n.content.includes('失败'))!
  expect(tile.content).toContain(scope_detail)
})
