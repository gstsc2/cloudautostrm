import { afterEach, expect, it, vi } from 'vitest'
import { createSSRApp, nextTick, ssrContextKey, type Component } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { renderer, root } from '@/components/business/settings/dl302/__tests__/workbenchHost'
import FileManagerPage from '@/pages/FileManagerPage.vue'
import DocsPage from '@/pages/DocsPage.vue'
import OrganizeRunDrawer from '@/components/business/monitor/OrganizeRunDrawer.vue'
import ThreeWayReconcileCard from '@/components/business/settings/ThreeWayReconcileCard.vue'
import StrmDirectoryPreviewCard from '@/components/business/settings/StrmDirectoryPreviewCard.vue'
import CredentialsHealthCard from '@/components/business/settings/CredentialsHealthCard.vue'
import Dl2PlaybackProbeCard from '@/components/business/playback/Dl2PlaybackProbeCard.vue'

const { browse, push, query, http, toast } = vi.hoisted(() => ({
  browse: vi.fn(), push: vi.fn(), query: {} as Record<string, string>,
  http: { get: vi.fn(), post: vi.fn() },
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() },
}))
vi.mock('vue-router', async original => ({
  ...await original<typeof import('vue-router')>(),
  useRoute: () => ({ query, hash: '' }), useRouter: () => ({ push }),
}))
vi.mock('@/api/http', () => ({ http }))
vi.mock('@/composables/useUiPreferences', () => ({ useUiPreferences: () => ({}) }))
vi.mock('@tanstack/vue-query', async original => ({
  ...await original<typeof import('@tanstack/vue-query')>(), useQueryClient: () => ({}),
}))
vi.mock('@/api/organizeHub', () => ({
  fetchStorageSources: async () => [
    { storage_kind: 'cloud', source_key: 'account:8', account_id: 8, drive_type: 'quark', root_path: '/' },
    { storage_kind: 'local', source_key: 'local:1', root_path: '/' },
  ],
  fetchManualOrganizeState: async () => ({ running: false }),
  browseStorageDir: browse,
}))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ permissions: [] }) }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast }) }))
vi.mock('@/composables/useConfirmDialog', () => ({ useConfirmDialog: () => ({ confirm: async () => true }) }))

let app: ReturnType<typeof renderer.createApp> | undefined
async function mount(component: Component, props = {}) {
  app = renderer.createApp({ ...component, render: () => null }, props)
  app.provide(ssrContextKey, {})
  const state = app.mount(root).$.setupState as Record<string, any>
  await new Promise(resolve => setImmediate(resolve))
  await nextTick()
  return state
}

afterEach(() => {
  app?.unmount()
  app = undefined
  for (const key of Object.keys(query)) delete query[key]
  vi.unstubAllGlobals()
  vi.resetAllMocks()
})

it('从目录预览直达本机目录，空目录不提示截断，连续进入同一目录只读取一次', async () => {
  http.get.mockResolvedValue({ data: { accounts: [] } })
  const preview = await mount(StrmDirectoryPreviewCard)
  preview.openStrmInFileManager()
  expect(push).toHaveBeenCalledWith({ path: '/organize/files', query: { source_key: 'local:1', path: '/strm' } })
  app?.unmount()
  Object.assign(query, { account_id: '8' }, push.mock.calls[0][0].query)
  browse.mockResolvedValue({ path: '/strm', truncated: true, items: [] })
  const page = await mount(FileManagerPage)
  expect(browse).toHaveBeenCalledWith({ source_key: 'local:1', path: '/strm', refresh: false }, expect.any(AbortSignal))
  expect(page.browseTruncated).toBe(false)
  await page.loadDir(true)
  expect(toast.success).toHaveBeenCalledWith('已刷新当前目录')
  browse.mockClear()
  browse.mockResolvedValue({ path: '/strm/剧集', truncated: true, items: [{ name: '第一集' }] })
  await Promise.all([page.loadDir(false, '/strm/剧集'), page.loadDir(false, '/strm/剧集')])
  expect(browse).toHaveBeenCalledOnce()
  expect(browse.mock.calls[0][1].aborted).toBe(false)
  expect(page.browseTruncated).toBe(false)
  const listing = { path: '/strm/剧集', browse_profile: { max_items: 1000 }, truncated: true }
  browse.mockResolvedValue({ ...listing, items: Array(999).fill({ name: '剧集' }) })
  await page.loadDir(true)
  expect(page.browseTruncated).toBe(false)
  expect(toast.success).toHaveBeenLastCalledWith('已刷新当前目录')
  browse.mockResolvedValue({ ...listing, items: Array(1000).fill({ name: '剧集' }) })
  await page.loadDir(true)
  expect(page.browseTruncated).toBe(true)
  browse.mockResolvedValue({ ...listing, truncated: false, items: Array(1000).fill({ name: '剧集' }) })
  await page.loadDir(true)
  expect(page.browseTruncated).toBe(false)
})

it('按账号检查坏链，切换到全部账号后清除上次结果并取消范围限制', async () => {
  http.get.mockResolvedValue({ data: [] })
  http.post.mockResolvedValueOnce({ data: { account_id: 8, broken: 0 } })
    .mockResolvedValueOnce({ data: { broken: 0 } })
  const card = await mount(ThreeWayReconcileCard)
  card.selectAccountAndLoad(8)
  await card.handleHealthCheck()
  expect(http.post).toHaveBeenCalledWith('/dl302/strm/health-check', { account_id: 8, auto_heal: false, limit: 500 })
  expect(card.scopeUnconfirmed).toBe(false)
  await card.handleHealthCheck()
  expect(card.scopeUnconfirmed).toBe(true)
  await card.handleHealthCheck(true)
  expect(http.post).toHaveBeenCalledTimes(2)
  card.selectAccountAndLoad(null)
  expect(card.healthResult).toBeNull()
  http.post.mockResolvedValueOnce({ data: { broken: 0 } })
  await card.handleHealthCheck()
  expect(http.post).toHaveBeenLastCalledWith('/dl302/strm/health-check', { auto_heal: false, limit: 500 })
})

it('只看需关注时区分账号都正常和没有账号', async () => {
  http.get.mockResolvedValue({ data: { accounts: Array.from({ length: 7 }, () => ({ expires_hint: '正常' })) } })
  const state = await mount(CredentialsHealthCard)
  const render = () => renderToString(createSSRApp({ ...CredentialsHealthCard, setup: () => state }))
  state.onlyIssue = true
  expect(await render()).toContain('当前全部账号状态正常，暂无需要关注的账号')
  state.data = { accounts: [] }
  expect(await render()).toContain('暂无网盘账号')
})

it('播放检查显示中文状态，直连未提供原因时不留空括号', async () => {
  http.get.mockResolvedValue({ data: {} })
  const state = await mount(Dl2PlaybackProbeCard)
  const render = async () => (await renderToString(createSSRApp({ ...Dl2PlaybackProbeCard, setup: () => state })))
    .replace(/<[^>]*>/g, '')
  state.probeResult = {
    ok: true, stage1_input: { drive: 'quark', token_status: 'valid', anchor_status: 'valid' },
    stage3_resolve: { ok: true, effective_transport: 'redirect', transport_reason: 'drive_default' },
    stage4_upstream: { ok: true, probe_method: 'range_fallback', http_status: 206 },
  }
  const text = await render()
  for (const label of ['驱动：夸克', '访问凭证：有效', '直连（网盘默认设置）', '改用分段读取']) expect(text).toContain(label)
  state.probeResult.stage3_resolve.transport_reason = ' '
  expect(await render()).not.toContain('直连（）')
})

it('过滤选中的空跑，保留有变化、统计不明和运行异常的记录', async () => {
  const drawer = await mount(OrganizeRunDrawer, { open: false, taskId: 1, taskName: '整理', selectedRunId: null })
  const stats = { new_files: 0, changed_files: 0, applied: 0, failed: 0, errors: [] }
  const empty = { id: 1, status: 'success', stats_json: JSON.stringify(stats) }
  const failed = { ...empty, id: 5, status: 'failed', message: 'SQLAlchemy: database is locked' }
  drawer.runs = [empty, { ...empty, id: 2, stats_json: stats },
    { ...empty, id: 3, stats_json: { ...stats, changed_files: 1 } },
    { ...empty, id: 4, stats_json: '{' }, failed]
  drawer.detail = empty
  expect(drawer.visibleRuns).toHaveLength(5)
  drawer.hideZeroChangeRuns = true
  expect(drawer.visibleRuns.map((run: { id: number }) => run.id)).toEqual([3, 4, 5])
  expect(drawer.detailHidden).toBe(true)
  drawer.detail = failed
  expect(drawer.detailHidden).toBe(false)
  expect(drawer.runSummary(failed)).toContain('运行异常')
  expect(drawer.runError).toContain('稍后重试')
  expect(drawer.runError).not.toMatch(/SQLAlchemy|失败 0/)
})

it('从文档正文查找夸克和 WebDAV，忽略大小写并保留章节链接', async () => {
  vi.stubGlobal('window', Object.assign(new EventTarget(), { scrollY: 0 }))
  vi.stubGlobal('document', { documentElement: {} })
  const page = await mount(DocsPage)
  const docs = createSSRApp({ ...DocsPage, setup: () => page })
  docs.component('RouterLink', { inheritAttrs: false, setup: (_, { slots }) => () => slots.default?.() })
  const html = await renderToString(docs)
  const sections = Array.from(html.matchAll(/<section[^>]* id="([^"]+)"[^>]*>([\s\S]*?)<\/section>/g),
    ([, id, body]) => ({ id, textContent: body.replace(/<[^>]+>/g, '') }))
  page.pageRootRef = { querySelectorAll: (selector: string) => selector === 'section[id]' ? sections : [] }
  for (const term of ['夸克', ' wEbDaV ']) {
    page.tocSearchQuery = term
    const ids = page.filteredTocGroups.flatMap((group: any) => group.children.map((child: any) => child.id))
    expect(ids).toContain('external-playback')
    expect(ids).not.toContain('regex-basics')
  }
  page.tocSearchQuery = '查无此章节'
  expect(page.filteredTocGroups).toEqual([])
})
