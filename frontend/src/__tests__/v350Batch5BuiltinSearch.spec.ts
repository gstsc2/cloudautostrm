import { readFileSync } from 'node:fs'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ssrContextKey, type App } from 'vue'
import { renderer, root } from '@/components/business/settings/dl302/__tests__/workbenchHost'
import Dialog from '@/components/business/drama/ResourceSearchDialog.vue'
import Subscription from '@/components/business/subscriptions/CreateSubscriptionModal.vue'
import Section from '@/components/business/settings/system/ResourceSearchSection.vue'
import { createHttpClient, http } from '@/api/http'
import { enableBuiltinSources } from '@/api/resourceSearch'

const { toast, recordFailure, mutate } = vi.hoisted(() => ({
  mutate: vi.fn(),
  toast: { error: vi.fn(), success: vi.fn() }, recordFailure: vi.fn(),
}))
vi.mock('@/lib/troubleshootingSnapshot', () => ({ recordFailure, buildTroubleshootingSummary: vi.fn() }))
vi.mock('@/lib/errorCatalog', () => ({ ensureErrorCatalogLoaded: vi.fn(), resolveCatalogEntry: vi.fn() }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast }) }))
vi.mock('@/router', () => ({ default: {} }))
vi.mock('vue-router', () => ({ useRouter: () => ({ push: vi.fn() }), onBeforeRouteLeave: vi.fn() }))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ permissions: ['task:write'] }) }))
vi.mock('@/components/business/drama/SharePreviewDialog.vue', () => ({ default: {} }))
vi.mock('@/components/business/drive/Cloud115DirPickerDialog.vue', () => ({ default: {} }))
vi.mock('@/components/ui/BaseModal.vue', () => ({ default: {} }))
vi.mock('@/api/tasks', () => ({ previewShare: vi.fn() }))
vi.mock('@/hooks/queries/settings', async () => {
  const { ref } = await import('vue')
  return { useResourceSearchSourcesQuery: () => ({ data: ref({ sources: [] }) }) }
})
vi.mock('@/hooks/mutations/settings', () => ({ usePatchResourceSearchSourceMutation: () => ({ mutate }) }))

let app: App | undefined
function mount(component: any, props = {}) {
  app = renderer.createApp({ ...component, render: () => null }, props)
  app.provide(ssrContextKey, {})
  return app.mount(root).$.setupState as Record<string, any>
}

function pending() {
  let resolve!: (v: any) => void
  let reject!: (e: unknown) => void
  const promise = new Promise<any>((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}

afterEach(() => {
  app?.unmount()
  app = undefined
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  vi.clearAllMocks()
})

describe('内置资源搜索', () => {
  it('FW-006 keeps inherited scopes on credential saves and preserves explicit choices', () => {
    vi.spyOn(http, 'get').mockResolvedValue({ data: { items: [] } })
    const vm = mount(Section)
    const scopes = ['115', 'magnet']
    vm.syncFormFromSources({ sources: [{
      key: 're0', enabled: false, drive_scopes_source: 'default', drive_scopes: scopes, default_drive_scopes: scopes,
    }] })
    vm.form.re0.tokenInput = ' test-value '
    vm.saveSource('re0')
    const payload = () => mutate.mock.lastCall![0].payload
    expect(payload()).toMatchObject({ enabled: true, token: 'test-value', server: 'https://re0.me' })
    expect(payload()).not.toHaveProperty('drive_scopes')
    expect(payload()).not.toHaveProperty('reset_drive_scopes')
    vm.toggleDriveScope('re0', 'magnet')
    vm.saveSource('re0')
    expect(payload().drive_scopes).toEqual(['115'])
    vm.clearDriveScopes('re0')
    vm.saveSource('re0')
    expect(payload().drive_scopes).toEqual([])
    vm.resetDriveScopesToDefault('re0')
    expect(payload()).toEqual({ reset_drive_scopes: true })
    vm.saveSource('re0')
    expect(payload()).not.toHaveProperty('drive_scopes')
    for (const key of Object.keys(vm.form)) {
      vm.saveSource(key)
      expect(payload()).not.toHaveProperty('drive_scopes')
    }
  })

  it('shows inherited settings and offers both sources for magnet subscriptions', () => {
    const read = (path: string) => readFileSync('src/components/business/' + path + '.vue', 'utf8')
    const section = read('settings/system/ResourceSearchSection')
    for (const label of ['Telegram 公开频道直搜', '蜜柑计划动漫源', 'form.net.server', 'CloudSaver',
      'channelNames', 'mikanime.tv', 'mikanani.me', '载入内置清单以便增删', '恢复内置默认']) {
      expect(section).toContain(label)
    }
    const modal = read('subscriptions/CreateSubscriptionModal')
    expect(modal).toContain("key: 'mikan', label: '蜜柑动漫（内置免配）'")
    expect(modal).toContain("key: 'tg_web', label: 'Telegram 公开频道'")
    for (const text of [section, modal, read('drama/ResourceSearchDialog')]) {
      expect(text).toContain('一键启用内置免配源')
      expect(text).toContain('/settings?section=system&sub=network')
    }
  })

  it.each([['direct', 'net'], ['env_proxy', 'tg_web'], ['outbound_proxy', 'tg_web']])(
    'enables only the recommended switches for %s', async (mode, key) => {
      const data = { sources: [{ key: 'tg_web', proxy_mode: mode }] }
      vi.spyOn(http, 'get').mockResolvedValue({ data })
      const patch = vi.spyOn(http, 'patch').mockResolvedValue({ data })
      const signal = new AbortController().signal
      await enableBuiltinSources(signal)
      expect(patch.mock.calls).toEqual(['mikan', key].map(k => ['/resource-search/sources/' + k, { enabled: true }, { signal }]))
    })

  it('rechecks health and reruns the keyword after enabling', async () => {
    const get = vi.spyOn(http, 'get').mockResolvedValue({ data: { sources: [], data: [] } })
    vi.spyOn(http, 'patch').mockResolvedValue({ data: { sources: [] } })
    const vm = mount(Dialog, { visible: true, initialQuery: '沙丘' })
    await vm.enableSources()
    expect(get).toHaveBeenCalledWith('/resource-search/health', expect.objectContaining({ params: { force: true } }))
    expect(get).toHaveBeenCalledWith('/tasks/suggestions', expect.objectContaining({
      params: expect.objectContaining({ q: '沙丘', refresh: true }),
    }))
  })

  it('aborts on keyword change, re-search, close and unmount, discarding late successes and failures', async () => {
    const calls: Array<ReturnType<typeof pending> & { signal: AbortSignal }> = []
    const health = pending()
    let healthSignal: AbortSignal | undefined
    vi.spyOn(http, 'get').mockImplementation((url, config) => {
      const signal = config!.signal as AbortSignal
      if (url.includes('health')) {
        healthSignal = signal
        return health.promise
      }
      const request = { ...pending(), signal }
      calls.push(request)
      return request.promise
    })
    const vm = mount(Dialog, { visible: true, initialQuery: '旧标题' })
    vm.query = '新标题'
    expect(calls[0].signal.aborted).toBe(true)
    expect(healthSignal?.aborted).toBe(true)
    const first = vm.doSearch(0)
    const next = vm.doSearch(1)
    expect(calls[1].signal.aborted).toBe(true)
    calls[1].reject({ code: 'ERR_CANCELED' })
    await first
    expect(vm.search.loading).toBe(true)
    calls[2].resolve({ data: { data: [], message: '新结果' } })
    await next
    calls[0].resolve({ data: { data: [{ shareurl: 'old' }], message: '旧结果' } })
    await Promise.resolve()
    expect(vm.search.message).toBe('新结果')
    expect(vm.search.items).toEqual([])
    const closing = vm.doSearch(0)
    vm.close()
    expect(calls[3].signal.aborted).toBe(true)
    expect(healthSignal?.aborted).toBe(true)
    calls[3].reject({ name: 'CanceledError' })
    health.resolve({ data: { healthy_count: 99 } })
    await closing
    expect(vm.sourceHealth).toBeNull()
    expect(vm.search.message).toBe('')
    expect(vm.search.loading).toBe(false)
    const leaving = vm.doSearch(0)
    app!.unmount()
    app = undefined
    expect(calls[4].signal.aborted).toBe(true)
    calls[4].reject(new Error('late'))
    await leaving
    expect(vm.search.message).toBe('')
    expect(toast.error).not.toHaveBeenCalled()
  })

  it('cancels both search and health on pagehide before late responses settle', async () => {
    const page = new EventTarget()
    vi.stubGlobal('window', page)
    const late = pending()
    const get = vi.spyOn(http, 'get').mockReturnValue(late.promise)
    const vm = mount(Dialog, { visible: true, initialQuery: '测试' })
    expect(get).toHaveBeenCalledTimes(2)
    page.dispatchEvent(new Event('pagehide'))
    for (const [, options] of get.mock.calls) expect(options?.signal?.aborted).toBe(true)
    late.resolve({ data: { healthy_count: 123, message: '迟到结果', data: [] } })
    await new Promise(resolve => setTimeout(resolve, 0))
    expect(vm.search.loading).toBe(false)
    expect(vm.search.message).toBe('')
    expect(vm.sourceHealth).toBeNull()
    expect(toast.error).not.toHaveBeenCalled()
  })

  it('discards source and offline account responses when the subscription modal closes', async () => {
    const late = pending()
    const get = vi.spyOn(http, 'get').mockReturnValue(late.promise)
    const vm = mount(Subscription, { open: true, initialSource: 'magnet' })
    expect(get).toHaveBeenCalledTimes(2)
    vm.closeModal()
    for (const [, options] of get.mock.calls) expect(options?.signal?.aborted).toBe(true)
    late.resolve({ data: { sources: [{ key: 'tg_web', proxy_mode: 'direct' }], accounts: ['old'] } })
    await new Promise(resolve => setTimeout(resolve, 0))
    expect(vm.loadingSources).toBe(false)
    expect(vm.sourceStatusMap).toEqual({})
    expect(vm.offlineAccounts).toEqual([])
    expect(toast.error).not.toHaveBeenCalled()
  })

  it('never emits TG or probe notifications after replacement or cancellation', async () => {
    const probe = pending()
    const tg = pending()
    const get = vi.spyOn(http, 'get').mockReturnValue(probe.promise)
    const post = vi.spyOn(http, 'post').mockReturnValue(tg.promise)
    const vm = mount(Section)
    const retry = vm.loadSourceHealth(true)
    expect(get.mock.calls[0][1]?.signal?.aborted).toBe(true)
    vm.tgTestKeyword = '旧标题'
    const test = vm.handleTestTgUserSearch()
    vm.tgTestKeyword = '新标题'
    expect(post.mock.calls[0][2]?.signal?.aborted).toBe(true)
    tg.resolve({ data: { ok: false, error: '过期' } })
    probe.reject({ name: 'AbortError' })
    await Promise.all([retry, test])
    expect(vm.tgTestResult).toBeNull()
    expect(vm.tgTesting).toBe(false)
    expect(vm.probingHealth).toBe(false)
    expect(toast.error).not.toHaveBeenCalled()
  })

  it.each([{ code: 'ERR_CANCELED' }, { name: 'AbortError' }, { name: 'CanceledError' }])(
    'does not retry, toast or record canceled requests %o', async error => {
      const adapter = vi.fn(async config => { throw { ...error, config } })
      await expect(createHttpClient().get('/tasks/suggestions', { adapter })).rejects.toMatchObject(error)
      expect(adapter).toHaveBeenCalledTimes(1)
      expect(recordFailure).not.toHaveBeenCalled()
      expect(toast.error).not.toHaveBeenCalled()
    })
})
