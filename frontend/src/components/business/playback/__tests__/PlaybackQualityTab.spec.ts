import { playbackMessage } from '@/lib/playbackDiagnosis'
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
    id: 'playback-quality-v322-test',
    inlineTemplate: true,
    templateOptions: { compilerOptions: { isCustomElement: () => false } },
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
    onMounted: (fn: () => unknown) => lifecycle.mounted.push(fn),
    onBeforeUnmount: (fn: () => unknown) => lifecycle.unmounted.push(fn),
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
  if (v.component?.subTree) walkVNodes(v.component.subTree, visitor)
  if (Array.isArray(node)) {
    for (const item of node) walkVNodes(item, visitor)
  }
}

function extractText(n: unknown): string {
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

function collectButtonHandlers(vnodeTree: unknown): Array<{ text: string; onClick: () => unknown }> {
  const buttons: Array<{ text: string; onClick: () => unknown }> = []
  walkVNodes(vnodeTree, (v) => {
    const onClick = v?.props?.onClick
    if (typeof onClick === 'function') {
      buttons.push({ text: extractText(v).trim(), onClick })
    }
  })
  return buttons
}

function findDialogProps(vnodeTree: unknown): any {
  let found: any = null
  walkVNodes(vnodeTree, (v) => {
    if (v?.type?.name === 'ResourceSearchDialogStub') {
      found = v.props
    }
  })
  return found
}

const SFC_PATH = path.resolve(__dirname, '..', 'PlaybackQualityTab.vue')

describe('PlaybackQualityTab (v3.2.2)', () => {
  const mockFetchSummary = vi.fn()
  const mockToastError = vi.fn()
  const mockToastSuccess = vi.fn()
  const mountedHooks: Array<() => unknown> = []
  const unmountedHooks: Array<() => unknown> = []

  const ResourceSearchDialogStub = defineComponent({
    name: 'ResourceSearchDialogStub',
    props: { visible: Boolean, initialQuery: String },
    emits: ['update:visible', 'select'],
    render() {
      return h('div', { 'data-dialog-visible': String(this.visible), 'data-query': this.initialQuery })
    },
  })

  function mountComponent() {
    const comp = loadCompiledSfc(
      SFC_PATH,
      {
        '@/api/v218Ops': { fetchPlaybackQualitySummary: mockFetchSummary },
        '@/lib/playbackDiagnosis': { playbackMessage },
        '@/lib/clipboard': { copyToClipboard: vi.fn().mockResolvedValue(true) },
        '@/components/business/drama/ResourceSearchDialog.vue': { __esModule: true, default: ResourceSearchDialogStub },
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
        '@/composables/useToast': {
          useToast: () => ({ toast: { success: mockToastSuccess, error: mockToastError, info: vi.fn() } }),
        },
        '@/lib/monitorOrganize': { formatTime: (v: string) => v || '—' },
      },
      { mounted: mountedHooks, unmounted: unmountedHooks },
    )
    const renderFn = comp.setup({}, { expose: () => {}, emit: () => {}, attrs: {}, slots: {} })
    return {
      renderFn,
      renderHtml: async () => renderToString(createSSRApp(defineComponent({ render: () => renderFn({}, []) }))),
    }
  }

  beforeEach(() => {
    mountedHooks.length = 0
    unmountedHooks.length = 0
    mockFetchSummary.mockReset()
    mockToastError.mockReset()
    mockToastSuccess.mockReset()
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('uses single summary request, derives Top 20 locally without re-fetching, wires v-model:visible close, and cancels stale requests', async () => {
    const calls: Array<{ hours: string; signal?: AbortSignal; deferred: Deferred<any> }> = []
    mockFetchSummary.mockImplementation((hours: string, opts?: { signal?: AbortSignal }) => {
      const deferred = createDeferred<any>()
      calls.push({ hours, signal: opts?.signal, deferred })
      return deferred.promise
    })

    const { renderFn, renderHtml } = mountComponent()
    const initPromise = mountedHooks[0]()
    expect(calls).toHaveLength(1)
    expect(calls[0].hours).toBe('24')

    // Rapid switch to 7d aborts 24h in-flight request
    let buttons = collectButtonHandlers(renderFn({}, []))
    const btn7d = buttons.find((b) => b.text === '近 7 天')
    expect(btn7d).toBeDefined()
    btn7d!.onClick()
    expect(calls[0].signal?.aborted).toBe(true)
    expect(calls).toHaveLength(2)
    expect(calls[1].hours).toBe('7d')

    // Resolve latest (7d) first, then stale (24h) -> stale must not overwrite
    calls[1].deferred.resolve({
      hours: 168,
      total_plays: 10,
      total_errors: 2,
      errors_4xx: 1,
      errors_5xx: 1,
      error_rate: 0.2,
      avg_ttfb_ms: 95,
      cache_hit_rate: 0.8,
      transcode_ratio: 0.3,
      error_stage_distribution: {},
      proxy_mode_distribution: {},
      works: [
        {
          work_title: '异常影片A',
          plays: 4,
          errors: 2,
          errors_4xx: 1,
          errors_5xx: 1,
          error_rate: 0.5,
          error_stage_distribution: {},
          avg_ttfb_ms: 60,
          proxy_mode_distribution: {},
          cache_hit_rate: 0.5,
          transcode_ratio: 0.5,
          drives: ['115'],
          last_played_at: '2026-12-11T00:00:00Z',
          sample_path: '/a.mkv',
          last_error: 'local_denied',
        },
        {
          work_title: '慢响应影片B',
          plays: 6,
          errors: 0,
          errors_4xx: 0,
          errors_5xx: 0,
          error_rate: 0,
          error_stage_distribution: {},
          avg_ttfb_ms: 320,
          proxy_mode_distribution: {},
          cache_hit_rate: 1.0,
          transcode_ratio: 0,
          drives: ['quark'],
          last_played_at: '2026-12-11T00:00:00Z',
          sample_path: '/b.mkv',
          last_error: null,
        },
      ],
    })
    await Promise.resolve()
    await nextTick()

    calls[0].deferred.resolve({
      hours: 24,
      total_plays: 999,
      total_errors: 0,
      errors_4xx: 0,
      errors_5xx: 0,
      error_rate: 0,
      avg_ttfb_ms: 1,
      cache_hit_rate: 1,
      transcode_ratio: 0,
      error_stage_distribution: {},
      proxy_mode_distribution: {},
      works: [],
    })
    await initPromise
    await nextTick()

    const errHtml = await renderHtml()
    expect(errHtml).toContain('异常影片A')
    expect(errHtml).toContain('本地准入拦截')
    expect(errHtml).not.toContain('local_denied')
    expect(errHtml).not.toContain('慢响应影片B')
    expect(errHtml).toContain('平均起播耗时（首包延迟）')
    expect(errHtml).toContain('转码播放占比')
    expect(errHtml).not.toContain('TTFB')
    expect(errHtml).toContain('min-w-[640px]')

    // Switching sort to slow MUST NOT trigger another network call
    buttons = collectButtonHandlers(renderFn({}, []))
    const slowBtn = buttons.find((b) => b.text === '按慢响应排序')
    expect(slowBtn).toBeDefined()
    slowBtn!.onClick()
    await nextTick()
    expect(calls).toHaveLength(2)

    const slowHtml = await renderHtml()
    expect(slowHtml).toContain('慢响应影片B')
    expect(slowHtml.indexOf('慢响应影片B')).toBeLessThan(slowHtml.indexOf('异常影片A'))

    // Open "去换链" dialog and verify v-model:visible update:visible closes it
    buttons = collectButtonHandlers(renderFn({}, []))
    const replaceBtn = buttons.find((b) => b.text.includes('去换链'))
    expect(replaceBtn).toBeDefined()
    replaceBtn!.onClick()
    await nextTick()

    let dialogProps = findDialogProps(renderFn({}, []))
    expect(dialogProps?.visible).toBe(true)
    expect(typeof dialogProps?.['onUpdate:visible']).toBe('function')

    dialogProps['onUpdate:visible'](false)
    await nextTick()
    dialogProps = findDialogProps(renderFn({}, []))
    expect(dialogProps?.visible).toBe(false)

    // Unmount aborts any new in-flight request
    buttons = collectButtonHandlers(renderFn({}, []))
    const refreshBtn = buttons.find((b) => b.text.includes('刷新质量看板'))
    refreshBtn!.onClick()
    expect(calls).toHaveLength(3)
    expect(calls[2].signal?.aborted).toBe(false)
    unmountedHooks.forEach((fn) => fn())
    expect(calls[2].signal?.aborted).toBe(true)
  })
})
