import axios from 'axios'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { compile, ssrContextKey } from 'vue'
import { compileScript, parse } from 'vue/compiler-sfc'
import { createMemoryHistory, createRouter } from 'vue-router'
import { http } from '@/api/http'
import { renderer, root } from '@/components/business/settings/dl302/__tests__/workbenchHost'
import pageSource from '@/pages/OperationLogsPage.vue?raw'
import railSource from '@/components/business/settings/SettingsSubRail.vue?raw'
import OperationLogsPage from '@/pages/OperationLogsPage.vue'

vi.mock('@/api/http', async () => ({
  http: (await import('axios')).default.create({ baseURL: '/api' }),
}))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ permissions: ['audit:read'] }) }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast: { error: vi.fn() } }) }))
vi.mock('@/components/business/settings/AuditLogSection.vue', () => ({ __esModule: true, default: () => '审计记录' }))
vi.mock('@/components/ui/page-header/PageHeader.vue', () => ({ default: () => null }))
vi.mock('@/components/ui/page-frame/PageFrame.vue', () => ({ default: { template: '<slot />' } }))
vi.mock('@/components/ui/BaseModal.vue', () => ({ default: () => null }))
vi.mock('@/components/ui/input', () => ({ Input: 'input' }))
vi.mock('@/components/ui/button', () => ({ Button: 'button' }))
vi.mock('@/components/business/settings/SettingsSubRail.vue', async importOriginal => {
  const { default: rail } = await importOriginal<typeof import('@/components/business/settings/SettingsSubRail.vue')>()
  return { default: { ...rail, render: clientRender(railSource) } }
})

// Vitest's Node transform supplies SSR renderers. Compile the client templates
// for the Vue test host so clicks and v-model run against the real setup logic.
function clientRender(source: string) {
  const { descriptor } = parse(source)
  const { bindings } = compileScript(descriptor, { id: 'logs' })
  return compile(descriptor.template!.content, { bindingMetadata: bindings, prefixIdentifiers: true })
}

const page = { ...OperationLogsPage, render: clientRender(pageSource) }

const requests: URLSearchParams[] = []
http.defaults.adapter = async config => {
  const url = new URL(axios.getUri(config), 'http://localhost')
  if (url.pathname === '/api/operation-logs') requests.push(url.searchParams)
  const data = { items: [], modules: ['workflow'], total: 0, running_count: 0 }
  return { config, data, status: 200, statusText: 'OK', headers: {} }
}

const settle = () => new Promise(resolve => setImmediate(resolve))
let app: ReturnType<typeof renderer.createApp>

async function mount(path = '/logs?hours=24&status=failed') {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/logs', component: OperationLogsPage }],
  })
  await router.push(path)
  app = renderer.createApp(page)
  app.use(router)
  app.provide(ssrContextKey, {})
  app.mount(root)
  await settle()
  return router
}

function button(text: string) {
  return root.all().find(node => node.tag === 'button' && node.content.trim() === text)!
}

async function click(text: string) {
  button(text).props.onClick()
  await settle()
}

async function chooseFilter(label: string, value: string) {
  const select = root.all().find(node => node.tag === 'select' && node.content.includes(label))!
  for (const option of select.options) option.selected = option.value === value
  // The host stores @change as a prop, while v-model uses a DOM listener.
  select.dispatchEvent(new Event('change'))
  select.props.onChange()
  await settle()
}

afterEach(() => {
  app.unmount()
  requests.length = 0
})

describe('R5-P2-02 运行日志筛选', () => {
  it('shows the removable time limit and requests failed logs from the last 24 hours', async () => {
    await mount()
    expect(button('近 24 小时').props['aria-label']).toBe('清除近 24 小时筛选')
    expect(requests).toHaveLength(1)
    expect(Object.fromEntries(requests[0])).toMatchObject({ hours: '24', status: 'failed' })
  })

  it('全部日志 clears the drill-down in the URL and list request, including after reload', async () => {
    const router = await mount('/logs?hours=24&status=failed&module=workflow&action=run&target_id=7&q=test&tab=logs')
    await click('全部日志')
    expect(router.currentRoute.value.query).toEqual({ tab: 'logs' })
    expect(root.content).not.toContain('近 24 小时')
    expect(requests).toHaveLength(2)
    const unfiltered = { page: '1', page_size: '25' }
    expect(Object.fromEntries(requests[1])).toEqual(unfiltered)

    const path = router.currentRoute.value.fullPath
    app.unmount()
    await mount(path)
    expect(Object.fromEntries(requests[2])).toEqual(unfiltered)
  })

  it('removing 近 24 小时 keeps the failed status', async () => {
    const router = await mount()
    await click('近 24 小时')
    expect(router.currentRoute.value.query).toEqual({ status: 'failed' })
    expect(root.content).not.toContain('近 24 小时')
    expect(requests).toHaveLength(2)
    expect(requests[1].has('hours')).toBe(false)
    expect(requests[1].get('status')).toBe('failed')
  })

  it('clearing the status keeps the time limit visible until explicitly removed', async () => {
    const router = await mount()
    await chooseFilter('全部状态', '')
    expect(router.currentRoute.value.query).toEqual({ hours: '24' })
    expect(requests[1].has('status')).toBe(false)
    expect(requests[1].get('hours')).toBe('24')
    await click('近 24 小时')
    expect(router.currentRoute.value.query).toEqual({})
    expect(Object.fromEntries(requests[2])).toEqual({ page: '1', page_size: '25' })
  })

  it('keeps workflow selected without restoring hours or status after 审计日志 → 运行日志', async () => {
    const router = await mount()
    await click('全部日志')
    await chooseFilter('全部模块', 'workflow')
    expect(router.currentRoute.value.query).toEqual({ module: 'workflow' })
    await click('审计日志')
    expect(root.content).toContain('审计记录')
    await click('运行日志')
    expect(router.currentRoute.value.query).toEqual({ tab: 'logs', module: 'workflow' })
    expect(root.content).not.toContain('近 24 小时')
    expect(requests).toHaveLength(4)
    for (const params of requests.slice(2)) {
      expect(Object.fromEntries(params)).toEqual({ module: 'workflow', page: '1', page_size: '25' })
    }
  })
})
