import { playbackMessage, proxyModeLabel } from '@/lib/playbackDiagnosis'
import { driveTypeLabel } from '@/utils/driveType'
import fs from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { compileScript, parse } from 'vue/compiler-sfc'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import * as realVue from 'vue'
import { createSSRApp, defineComponent, h, nextTick } from 'vue'
import { renderToString } from 'vue/server-renderer'

interface Deferred<T> {
  promise: Promise<T>
  resolve: (v: T) => void
  reject: (e: unknown) => void
}

function createDeferred<T>(): Deferred<T> {
  let resolve!: (v: T) => void
  let reject!: (e: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

function loadCompiledSfc(
  sfcPath: string,
  mocks: Record<string, unknown>,
  lifecycle: { mounted: Array<() => unknown>; unmounted: Array<() => unknown> },
) {
  const source = fs.readFileSync(sfcPath, 'utf8')
  const { descriptor } = parse(source, { filename: sfcPath })
  const compiled = compileScript(descriptor, {
    id: 'playback-telemetry-test',
    inlineTemplate: true,
    templateOptions: {
      compilerOptions: {
        isCustomElement: () => false,
      },
    },
  })
  const { outputText } = ts.transpileModule(compiled.content, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
      allowSyntheticDefaultImports: true,
    },
  })

  const vueMock = {
    ...realVue,
    onMounted: (fn: () => unknown) => {
      lifecycle.mounted.push(fn)
    },
    onBeforeUnmount: (fn: () => unknown) => {
      lifecycle.unmounted.push(fn)
    },
  }

  const iconProxy = new Proxy(
    {},
    {
      get: (_target, prop) => {
        if (prop === '__esModule') return true
        return defineComponent({
          name: String(prop),
          render() {
            return h('svg', { 'data-icon': String(prop) })
          },
        })
      },
    },
  )

  const customRequire = (id: string): unknown => {
    if (id === 'vue') return vueMock
    if (id === 'lucide-vue-next') return iconProxy
    if (id in mocks) return mocks[id]
    throw new Error(`Unmocked import in SFC test: ${id}`)
  }

  const mod: { exports: any } = { exports: {} }
  const fn = new Function('require', 'exports', 'module', outputText)
  fn(customRequire, mod.exports, mod)
  return mod.exports.default
}

function walkVNodes(node: unknown, visitor: (vnode: any) => void) {
  if (!node || typeof node !== 'object') return
  const v = node as any
  visitor(v)
  if (Array.isArray(v.children)) {
    for (const child of v.children) walkVNodes(child, visitor)
  } else if (v.children && typeof v.children === 'object' && typeof v.children.default === 'function') {
    walkVNodes(v.children.default(), visitor)
  }
  if (v.component?.subTree) {
    walkVNodes(v.component.subTree, visitor)
  }
  if (Array.isArray(node)) {
    for (const item of node) walkVNodes(item, visitor)
  }
}

function collectButtonHandlers(vnodeTree: unknown): Array<{ text: string; onClick: () => unknown }> {
  const buttons: Array<{ text: string; onClick: () => unknown }> = []
  const extractText = (n: unknown): string => {
    if (typeof n === 'string' || typeof n === 'number') return String(n)
    if (Array.isArray(n)) return n.map(extractText).join('')
    if (n && typeof n === 'object') {
      const obj = n as any
      if (typeof obj.children === 'string') return obj.children
      if (Array.isArray(obj.children)) return obj.children.map(extractText).join('')
      if (obj.children && typeof obj.children.default === 'function') {
        return extractText(obj.children.default())
      }
    }
    return ''
  }
  walkVNodes(vnodeTree, (v) => {
    const onClick = v?.props?.onClick
    if (typeof onClick === 'function') {
      buttons.push({ text: extractText(v).trim(), onClick })
    }
  })
  return buttons
}

function makeStats(total: number) {
  return {
    total,
    cache_hit_rate: 0.75,
    errors: 0,
    avg_ms: { resolve: 12, total: 35 },
    trend_granularity: 'hour',
    trend: total ? [{ bucket: '10:00', total, cache_hits: 0, errors: 0, avg_total_ms: 35 }] : [],
    hot_items: [],
    by_client: {},
    by_drive: { quark: total },
  }
}

const SFC_PATH = path.resolve(__dirname, '..', 'PlaybackTelemetryTab.vue')

describe('PlaybackTelemetryTab (v2.63.0 WP-2.1)', () => {
  const mockHttpGet = vi.fn()
  const mockToastError = vi.fn()
  const mockToastSuccess = vi.fn()
  const mockConfirm = vi.fn()
  const mockPurge = vi.fn()
  const mountedHooks: Array<() => unknown> = []
  const unmountedHooks: Array<() => unknown> = []

  function mountComponent() {
    const comp = loadCompiledSfc(
      SFC_PATH,
      {
        '@/api/http': { http: { get: mockHttpGet } },
        '@/api/extensionsHub': {
          purgePlaybackRecords: mockPurge,
        },
        '@/components/ui/button': {
          Button: defineComponent({
            props: { variant: String, size: String, disabled: Boolean },
            emits: ['click'],
            render() {
              return h(
                'button',
                { type: 'button', disabled: this.disabled, onClick: (e: unknown) => this.$emit('click', e) },
                this.$slots.default?.(),
              )
            },
          }),
        },
        '@/components/ui/skeleton': {
          Skeleton: defineComponent({
            render() {
              return h('div', { class: 'skeleton-stub' })
            },
          }),
        },
        '@/composables/useConfirmDialog': { useConfirmDialog: () => ({ confirm: mockConfirm }) },
        '@/composables/useToast': {
          useToast: () => ({ toast: { success: mockToastSuccess, error: mockToastError, info: vi.fn() } }),
        },
        '@/constants/permissions': { TASK_WRITE: 'task:write' },
        '@/utils/driveType': { driveTypeLabel },
        '@/lib/driveAuth': { extractErrorMessage: (_e: unknown, fallback: string) => fallback },
        '@/lib/monitorOrganize': { formatTime: (v: string) => v || '—' },
        '@/lib/playbackDiagnosis': { playbackMessage, proxyModeLabel, diagnosePlaybackRecord: () => null },
        '@/stores/auth': { useAuthStore: () => ({ permissions: ['task:write'] }) },
        'vue-router': { useRouter: () => ({ push: vi.fn() }) },
      },
      { mounted: mountedHooks, unmounted: unmountedHooks },
    )
    const renderFn = comp.setup({}, { expose: () => {}, emit: () => {}, attrs: {}, slots: {} })
    return {
      async renderButtons() {
        let buttons: ReturnType<typeof collectButtonHandlers> = []
        await renderToString(createSSRApp({
          render() {
            buttons = collectButtonHandlers(renderFn({}, []))
            return null
          },
        }))
        return buttons
      },
      renderHtml: async () => renderToString(createSSRApp(defineComponent({ render: () => renderFn({}, []) }))),
    }
  }

  beforeEach(() => {
    mountedHooks.length = 0
    unmountedHooks.length = 0
    mockHttpGet.mockReset()
    mockToastError.mockReset()
    mockToastSuccess.mockReset()
    mockConfirm.mockReset()
    mockPurge.mockReset()
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('does not flash empty prompt while loading === true, and shows empty prompt after resolving empty', async () => {
    const recordsDeferred = createDeferred<{ data: { total: number; page: number; page_size: number; items: any[] } }>()
    const statsDeferred = createDeferred<{ data: ReturnType<typeof makeStats> }>()
    const seedDeferred = createDeferred<{ data: any }>()

    mockHttpGet.mockImplementation((url: string) => {
      if (url === '/playback/records') return recordsDeferred.promise
      if (url === '/playback/stats') return statsDeferred.promise
      if (url === '/playback/seeding-dashboard') return seedDeferred.promise
      throw new Error(`Unexpected URL: ${url}`)
    })

    const { renderHtml } = mountComponent()
    expect(mountedHooks.length).toBeGreaterThan(0)

    // Start mounted load and keep in-flight
    const loadPromise = mountedHooks[0]()
    await nextTick()

    const loadingHtml = await renderHtml()
    expect(loadingHtml).toContain('skeleton-stub')
    expect(loadingHtml).not.toContain('暂无 302 播放记录')

    recordsDeferred.resolve({ data: { total: 0, page: 1, page_size: 50, items: [] } })
    statsDeferred.resolve({ data: makeStats(0) })
    seedDeferred.resolve({
      data: {
        hours: 24,
        summary: { total: 0, success: 0, failed: 0, seeded_accounts_count: 0 },
        by_target: [],
        by_source: [],
        active_leases: [],
        bound_accounts_count: 0,
        total_active_ips: 0,
        write_budget_snapshot: { accounts: {
          '43': { account_name: '影音子号', drive_type: '115', last_hour_attempts: 2 },
        } },
      },
    })
    await loadPromise
    await nextTick()

    const emptyHtml = await renderHtml()
    expect(emptyHtml).toContain('暂无 302 播放记录')
    expect(emptyHtml).not.toContain('采集 302 日志')
    expect(emptyHtml).toContain('Go 播放引擎实时自动记录')
    expect(emptyHtml).toContain('seeding-dashboard-card')
    expect(emptyHtml).toContain('影音子号')
    expect(emptyHtml).not.toContain('>43</span>')
  })

  it('cancels stale requests via reqSeq + AbortController on rapid window switch and skips stats on pagination', async () => {
    const calls: Array<{ url: string; params: any; signal?: AbortSignal; deferred: Deferred<any> }> = []
    mockHttpGet.mockImplementation((url: string, config?: any) => {
      const deferred = createDeferred<any>()
      calls.push({ url, params: config?.params, signal: config?.signal, deferred })
      return deferred.promise
    })

    const { renderButtons, renderHtml } = mountComponent()

    // 1. Initial mount load (24h)
    const initialLoad = mountedHooks[0]()
    expect(calls).toHaveLength(3)
    const req1Rec = calls[0]
    const req1Stats = calls[1]
    const req1Seed = calls[2]
    expect(req1Rec.signal?.aborted).toBe(false)

    // 2. Rapidly switch to 7天
    let buttons = await renderButtons()
    const btn7d = buttons.find((b) => b.text === '7天')
    expect(btn7d).toBeDefined()
    btn7d!.onClick()

    expect(req1Rec.signal?.aborted).toBe(true)
    expect(req1Stats.signal?.aborted).toBe(true)
    expect(req1Seed.signal?.aborted).toBe(true)
    expect(calls).toHaveLength(6)
    const req2Rec = calls[3]
    const req2Stats = calls[4]
    const req2Seed = calls[5]

    // 3. Rapidly switch to 30天
    buttons = await renderButtons()
    const btn30d = buttons.find((b) => b.text === '30天')
    expect(btn30d).toBeDefined()
    btn30d!.onClick()

    expect(req2Rec.signal?.aborted).toBe(true)
    expect(req2Stats.signal?.aborted).toBe(true)
    expect(req2Seed.signal?.aborted).toBe(true)
    expect(calls).toHaveLength(9)
    const req3Rec = calls[6]
    const req3Stats = calls[7]
    const req3Seed = calls[8]
    expect(req3Rec.signal?.aborted).toBe(false)
    expect(req3Stats.params).toEqual({ hours: 720, top_n: 10 })
    expect(req3Seed.params).toEqual({ hours: 720 })

    // 4. Resolve latest (30天) first, then resolve stale (24h) later -> stale must NOT overwrite
    req3Rec.deferred.resolve({
      data: {
        total: 120,
        page: 1,
        page_size: 50,
        items: [
          {
            id: 99,
            created_at: '2026-12-10T10:00:00Z',
            route: '/dl2/115/a.mkv',
            media_title: '最新30天影片',
            proxy_mode: 'redirect',
            seed_source_drive: '115',
            cache_hit: true,
            total_ms: 25,
            status_code: 302,
          },
        ],
      },
    })
    req3Stats.deferred.resolve({ data: makeStats(333) })
    req3Seed.deferred.resolve({
      data: {
        hours: 720,
        summary: { total: 12, success: 11, failed: 1, seeded_accounts_count: 2 },
        by_target: [],
        by_source: [],
        active_leases: [],
        bound_accounts_count: 0,
        total_active_ips: 0,
        write_budget_snapshot: {},
      },
    })
    await Promise.resolve()
    await nextTick()

    req1Rec.deferred.resolve({ data: { total: 10, page: 1, page_size: 50, items: [] } })
    req1Stats.deferred.resolve({ data: makeStats(111) })
    req1Seed.deferred.resolve({ data: null })
    req2Rec.deferred.reject({ name: 'CanceledError', code: 'ERR_CANCELED' })
    req2Stats.deferred.reject({ name: 'CanceledError', code: 'ERR_CANCELED' })
    req2Seed.deferred.reject({ name: 'CanceledError', code: 'ERR_CANCELED' })
    await initialLoad
    await nextTick()

    const afterRaceHtml = await renderHtml()
    expect(afterRaceHtml).toContain('333')
    expect(afterRaceHtml).toContain('网盘 夸克')
    expect(afterRaceHtml).not.toContain('>111<')
    expect(afterRaceHtml).toContain('最新30天影片')
    expect(mockToastError).not.toHaveBeenCalled()

    // 5. Pagination calls /playback/records ONLY and does NOT re-fetch /playback/stats
    const beforePageCalls = calls.length
    buttons = await renderButtons()
    const nextPageBtn = buttons.find((b) => b.text === '下一页')
    expect(nextPageBtn).toBeDefined()
    nextPageBtn!.onClick()

    expect(calls).toHaveLength(beforePageCalls + 1)
    const pageReq = calls[beforePageCalls]
    expect(pageReq.url).toBe('/playback/records')
    expect(pageReq.params.page).toBe(2)

    // 6. Unmount aborts any still in-flight request
    expect(pageReq.signal?.aborted).toBe(false)
    unmountedHooks.forEach((fn) => fn())
    expect(pageReq.signal?.aborted).toBe(true)
  })
})
