import { readFileSync } from 'node:fs'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createSSRApp, nextTick, ssrContextKey, type App } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { renderer, root } from '@/components/business/settings/dl302/__tests__/workbenchHost'
import CoordinateProbeCard from '@/components/business/settings/dl302/CoordinateProbeCard.vue'
import { translateCoordinate } from '@/api/coordinateBroker'

const { http, toast } = vi.hoisted(() => ({
  http: { get: vi.fn(), post: vi.fn() },
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() },
}))
vi.mock('@/api/http', () => ({ http }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast }) }))

const targets = [
  { target_id: 4, name: 'Home', kind: 'emby' },
  { target_id: 7, name: 'Study', kind: 'jellyfin' },
]
const report = {
  duration_ms: 340, budget_exhausted: false, summary: { ok: 1, warn: 0, fail: 0 },
  items: [{
    strm_rel_path: 'TV/S01.strm', strm: { anchor: 'verified' }, verdict: 'ok',
    cloud: { account_name: 'Account', full_path: '/Library/TV/S01.mkv' },
    reverse_proxy: { enabled: true }, media: { state: 'exists', matched_location: '/mnt/TV' }, hints: [],
  }],
}
let app: App | undefined
let state: Record<string, any>
function html() {
  return renderToString(createSSRApp({ ...CoordinateProbeCard, setup: () => state }))
}

async function mount() {
  app = renderer.createApp({ ...CoordinateProbeCard, render: () => null })
  app.provide(ssrContextKey, {})
  const vm = app.mount(root)
  state = vm.$.setupState
  await vi.waitFor(() => expect(state.loading).toBe(false))
  await nextTick()
}

beforeEach(() => {
  http.get.mockResolvedValueOnce({ data: { targets } })
})
afterEach(() => {
  app?.unmount()
  app = undefined
  vi.resetAllMocks()
  vi.unstubAllGlobals()
})

describe('Coordinate probe', () => {
  it('lazy mounts in the STRM panel and preserves request cancellation for translations', async () => {
    const panel = readFileSync('src/components/business/settings/dl302/Dl302StrmOpsPanel.vue', 'utf8')
    expect(panel).toContain('defineAsyncComponent')
    expect(panel).toContain('CoordinateProbeCard.vue')
    expect(panel).toMatch(/<CoordinateProbeCard v-if="coordinateOpen/)
    const signal = new AbortController().signal
    const input = { source: 'media' as const, path: '/a.strm', target_id: 4 }
    http.post.mockResolvedValue({ data: { ok: true } })
    await translateCoordinate(input, signal)
    expect(http.post).toHaveBeenCalledWith('/coordinate-broker/translate', input, { signal })
  })

  it('sends the chosen parameters, renders three columns and copies a usable rule on clipboard rejection', async () => {
    await mount()
    expect(http.post).not.toHaveBeenCalled()
    state.targetId = 7
    state.sampleSize = 21
    await nextTick()
    await state.run()
    expect(http.post).not.toHaveBeenCalled()
    state.sampleSize = 8
    await nextTick()
    http.post.mockResolvedValue({ data: report })
    http.get.mockResolvedValueOnce({ data: {
      recommended_strm_path_map: [{ from_prefix: '/strm', to_prefix: '/mnt' }], reason: '已匹配',
    } })
    await state.run()
    await nextTick()
    expect(http.post).toHaveBeenCalledWith('/coordinate-broker/probe', {
      target_id: 7, sample_size: 8, strm_rel_paths: [], check_media_server: true, check_reverse_proxy: true,
    }, expect.objectContaining({ signal: expect.any(AbortSignal) }))
    expect(http.get.mock.calls[1][0]).toContain('/media-targets/7/virtual-folders/recommendation')
    const markup = await html()
    expect(markup.match(/<th /g)).toHaveLength(3)
    for (const text of ['TV/S01.strm', '/Library/TV/S01.mkv', '/mnt/TV', ':8097 已启用']) {
      expect(markup).toContain(text)
    }
    expect(markup).toContain('overflow-x-auto')
    expect(markup).not.toContain('overflow-hidden')
    expect(markup).toContain('min-w-[640px]')
    const removeChild = vi.fn()
    const area = { value: '', style: {}, setAttribute: vi.fn(), focus: vi.fn(), select: vi.fn(), setSelectionRange: vi.fn(), parentNode: { removeChild } }
    const execCommand = vi.fn(() => true)
    vi.stubGlobal('navigator', { clipboard: { writeText: vi.fn().mockRejectedValue(new Error('denied')) } })
    vi.stubGlobal('document', { body: { appendChild: vi.fn() }, createElement: () => area, execCommand })
    await state.copyMapping()
    expect(area.value).toBe('/strm => /mnt')
    expect(execCommand).toHaveBeenCalledWith('copy')
    expect(removeChild).toHaveBeenCalledWith(area)
    expect(toast.success).toHaveBeenCalled()
  })

  it('reports partial results as info and avoids another request after the deadline', async () => {
    await mount()
    http.post.mockResolvedValue({ data: { ...report, budget_exhausted: true } })
    await state.run()
    expect(toast.info).toHaveBeenCalledOnce()
    expect(await html()).toContain('部分结果')
    expect(http.get).toHaveBeenCalledTimes(1)
  })

  it('aborts stale requests and ignores late results after a target change or unmount', async () => {
    await mount()
    let resolve!: (value: unknown) => void
    http.post.mockImplementation(() => new Promise(done => { resolve = done }))
    const old = state.run()
    state.targetId = 7
    await nextTick()
    expect(http.post.mock.calls[0][2].signal.aborted).toBe(true)
    resolve({ data: report })
    await old
    expect(await html()).not.toContain('TV/S01')
    const last = state.run()
    app!.unmount()
    app = undefined
    expect(http.post.mock.calls[1][2].signal.aborted).toBe(true)
    resolve({ data: report })
    await last
    expect(http.get).toHaveBeenCalledTimes(1)
    expect(toast.error).not.toHaveBeenCalled()
  })
})
