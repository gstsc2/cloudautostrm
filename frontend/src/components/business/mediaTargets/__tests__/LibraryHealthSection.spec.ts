import { afterEach, expect, it, vi } from 'vitest'
import { h, nextTick } from 'vue'
import { body, renderer, root, type ElementNode } from '../../settings/dl302/__tests__/workbenchHost'
import BaseModal from '@/components/ui/BaseModal.vue'
import LibraryHealthSection from '../LibraryHealthSection.vue'

const { sync, toast, latest } = vi.hoisted(() => ({
  latest: vi.fn(),
  sync: vi.fn(),
  toast: { success: vi.fn(), info: vi.fn(), error: vi.fn() },
}))
// Keep the actual dialog and teleport, without CSS transitions in the Node renderer.
vi.mock('vue', async importOriginal => {
  const vue = await importOriginal<typeof import('vue')>()
  return { ...vue, Transition: vue.BaseTransition }
})
vi.mock('vue-router', () => ({ useRouter: () => ({ push: vi.fn() }) }))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ permissions: ['task:write'] }) }))
vi.mock('@/constants/permissions', () => ({ TASK_WRITE: 'task:write' }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast }) }))
vi.mock('@/api/opsCenter', () => ({
  fetchLibraryHealthLatest: latest,
  syncLibraryMediainfo: sync,
}))

let app: ReturnType<typeof renderer.createApp>
afterEach(() => {
  app.unmount()
  vi.unstubAllGlobals()
  vi.clearAllMocks()
})

async function mount(data: object) {
  latest.mockResolvedValue({ ...data, running: false })
  app = renderer.createApp(LibraryHealthSection)
  app.mount(root)
  await new Promise(resolve => setImmediate(resolve))
}

async function click(label: string, container = root) {
  const button = container.all().find(el => el.tag === 'button' && el.content.trim() === label)
  expect(button, label).toBeDefined()
  expect(button!.props.disabled).toBeFalsy()
  await button!.props.onClick()
  await nextTick()
}

it('cycles Tab inside the directory picker and restores the parent trigger on close', async () => {
  const win = new EventTarget()
  const doc = { body: { style: {} }, activeElement: null as ElementNode | null }
  vi.stubGlobal('document', doc)
  vi.stubGlobal('window', win)
  latest.mockResolvedValue({ running: false, available_roots: ['/', '/A'] })
  app = renderer.createApp(() => h(BaseModal, { open: true }, () => h(LibraryHealthSection)))
  function attachFocusMethods() {
    for (const dialog of body.all().filter(n => n.props.role === 'dialog')) {
      Object.assign(dialog, {
        querySelectorAll: () => dialog.all().filter(n => ['button', 'input'].includes(n.tag)).map(n => Object.assign(n, {
          tabIndex: 0, matches: () => !!n.props.disabled, closest: () => null, getClientRects: () => [{}],
          focus: () => { doc.activeElement = n },
        })),
      })
    }
  }
  app.mixin({ mounted: attachFocusMethods, updated: attachFocusMethods })
  app.mount(root)
  await new Promise(resolve => setImmediate(resolve))
  const trigger = body.all().find(n => n.tag === 'button' && n.content === '目录/')!
  doc.activeElement = trigger
  await click('目录/', body)
  const picker = body.all().filter(n => n.props.role === 'dialog')[1]
  const first = picker.all().find(n => n.tag === 'button')
  const last = picker.all().find(n => n.content === '确定' && n.tag === 'button')
  expect(doc.activeElement).toBe(first)
  for (const shiftKey of [true, false]) {
    const event = Object.assign(new Event('keydown', { cancelable: true }), { key: 'Tab', shiftKey })
    win.dispatchEvent(event)
    expect(event.defaultPrevented).toBe(true)
    expect(doc.activeElement).toBe(shiftKey ? last : first)
  }
  await click('/A', body)
  expect(doc.activeElement).toBe(trigger)
  expect(latest).toHaveBeenCalledOnce()
})

it('keeps preview and writes in the chosen directory and clears stale previews', async () => {
  sync.mockImplementation(async ({ root, dry_run }) => ({
    root, dry_run, total_strm: 1, ok: true, partial: !dry_run,
    message: dry_run ? '预计新增一项' : '有一个媒体库未能读取', would_create: 1,
  }))
  await mount({ available_roots: ['/', '/A', '/B'] })
  await click('目录/')
  await click('/A', body)
  await click('预演补齐')
  expect(sync).toHaveBeenLastCalledWith(expect.objectContaining({ root: '/A', dry_run: true, rescan_health: false }))
  expect(root.content).toContain('预计新增一项')
  await click('目录/A')
  await click('/B', body)
  expect(root.content).not.toContain('预计新增一项')
  await click('补齐 MediaInfo')
  expect(sync).toHaveBeenLastCalledWith(expect.objectContaining({ root: '/B', dry_run: false, rescan_health: true }))
  expect(toast.info).toHaveBeenLastCalledWith('有一个媒体库未能读取')
  expect(toast.success).not.toHaveBeenCalled()
})

it('groups selectable drives and media directories with a local-only notice and a custom path', async () => {
  await mount({ available_roots: ['/legacy'], root_groups: {
    all: [{ path: '/', label: '/（全部媒体库）', kind: 'all', badge: '推荐 · 仅读本地缓存' }],
    drives: [{ path: '/115', label: '/115', kind: 'drive', badge: '按网盘' }],
    media_dirs: [{ path: '/Emby', label: '/Emby', kind: 'media_dir', badge: '媒体目录' }],
  } })
  await click('目录/')
  expect(body.content).toContain('仅读取本地索引与 STRM 侧车，不联网请求网盘（0 风控）；巡检与补齐 MediaInfo 均限定在所选范围内。')
  expect(body.content).toMatch(/全部媒体库.*推荐 · 仅读本地缓存.*按网盘筛选.*115.*媒体目录.*Emby/)
  expect(body.content).not.toContain('/legacy')
  expect(body.all().some(n => n.props['aria-label'] === '自定义子目录')).toBe(true)
  sync.mockResolvedValue({ ok: true, dry_run: true, message: '预演完成' })
  for (const [before, label, path] of [['/', '/115按网盘', '/115'], ['/115', '/Emby媒体目录', '/Emby']]) {
    if (before !== '/') await click('目录' + before)
    await click(label, body)
    await click('预演补齐')
    expect(sync).toHaveBeenLastCalledWith(expect.objectContaining({ root: path }))
  }
})

it.each([0, 2])('reports write errors with %i successful writes', async written => {
  await mount({})
  sync.mockResolvedValue({ ok: written > 0, partial: true, written, write_failed: 3, message: '写入失败' })
  await click('补齐 MediaInfo')
  expect(written ? toast.info : toast.error).toHaveBeenCalledWith(expect.stringContaining('3 项写入失败'))
  expect(toast.success).not.toHaveBeenCalled()
})
