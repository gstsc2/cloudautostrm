import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createSSRApp, nextTick, reactive, ssrContextKey, type App } from 'vue'
import { renderToString, type SSRContext } from 'vue/server-renderer'
import { renderer, root } from '@/components/business/settings/dl302/__tests__/workbenchHost'
import SlotCutoverDialog from '@/components/business/drama/SlotCutoverDialog.vue'
import { TASK_READ, TASK_WRITE } from '@/constants/permissions'

const { http, toast, auth, invalidateQueries } = vi.hoisted(() => ({
  http: { get: vi.fn(), post: vi.fn() },
  toast: { success: vi.fn(), info: vi.fn(), error: vi.fn() },
  auth: { permissions: [] as string[] },
  invalidateQueries: vi.fn(),
}))
vi.mock('@/api/http', () => ({ http }))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => auth }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast }) }))
vi.mock('@tanstack/vue-query', () => ({ useQueryClient: () => ({ invalidateQueries }) }))

const path = '/tasks/7/slot-cutover/'
const classic = {
  task_id: 7, task_uid: 'uid-a', read_route: 'legacy', phase: 'idle',
  binding_version: 7, route_epoch: 3, data_epoch: 4, fence_epoch: 5, destructive_actions_allowed: false,
}
const active = { ...classic, read_route: 'v2', phase: 'active', route_epoch: 4 }
const verification = { verified: true, physical_files: 8, covered_pairs: 10, blockers: [], digest: 'private' }
const preview = () => ({
  ...classic, verification, can_confirm: true, preview_token: 'signed-token',
  preview_digest: 'private', expires_at: new Date(Date.now() + 300000).toISOString(),
})
const forbidden = /slot_v2|epoch|digest|idempotency_key|backfill|v1|v2|anchor_fid|legacy|永久|免费|signed-token|private|uid-a/i
const silent = { headers: { 'X-Silent-Toast': '1' } }
let app: App | undefined
let state: Record<string, any>
let task: { id: number; taskname: string; task_uid: string }

function mount() {
  task = reactive({ id: 7, taskname: '山海', task_uid: 'uid-a' })
  app = renderer.createApp({ ...SlotCutoverDialog, render: () => null }, { open: true, task })
  app.provide(ssrContextKey, {})
  state = app.mount(root).$.setupState
}

async function dialog() {
  await vi.waitFor(() => expect(state.loading).toBe(false))
  const context: SSRContext = {}
  await renderToString(createSSRApp({ ...SlotCutoverDialog, setup: () => state }, { open: true, task }), context)
  const html = context.teleports!.body
  expect(html).toContain('分集记录升级核对')
  const labels = Array.from(html.matchAll(/(?:title|aria-label)="([^"]*)"/g), match => match[1])
  expect([html.replace(/<[^>]+>/g, ''), ...labels].join(' ')).not.toMatch(forbidden)
  return html
}

beforeEach(() => {
  auth.permissions = [TASK_READ, TASK_WRITE]
})
afterEach(() => {
  app?.unmount()
  app = undefined
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.resetAllMocks()
})

describe('单任务分集记录核对', () => {
  it('只读核对后升级，防止连点，按最新状态切回，下一次升级使用新的随机标识', async () => {
    const again = { ...classic, route_epoch: 5 }
    http.get.mockResolvedValueOnce({ data: classic }).mockResolvedValueOnce({ data: preview() })
      .mockResolvedValueOnce({ data: active }).mockResolvedValueOnce({ data: again })
      .mockResolvedValueOnce({ data: { ...preview(), ...again } })
    http.post.mockResolvedValueOnce({ data: { ...active, action: 'activate', status: 'committed' } })
      .mockResolvedValueOnce({ data: { ...again, action: 'rollback', status: 'committed' } })
      .mockResolvedValueOnce({ data: { ...again, action: 'activate', status: 'running' } })
    mount()
    const html = await dialog()
    for (const text of ['modal-surface', 'rounded-[24px]', 'sm:rounded-[28px]', 'z-[80]', '经典记录模式',
      '核对通过，可安全升级', '确认升级', '8 个文件', '10 集', '不会移动、重命名或删除']) expect(html).toContain(text)
    expect(http.get.mock.calls.map(([url]) => url)).toEqual([path + 'status', path + 'preview'])
    const signal = http.get.mock.calls[0][1].signal
    expect(signal).toBeInstanceOf(AbortSignal)
    expect(http.get.mock.calls[1][1]).toEqual({ signal, ...silent })
    expect(http.post).not.toHaveBeenCalled()
    await Promise.all([state.submit(), state.submit()])
    expect(http.post).toHaveBeenCalledTimes(1)
    const expected = {
      task_uid: 'uid-a', preview_token: 'signed-token', expected_binding_version: 7,
      expected_route_epoch: 3, idempotency_key: expect.stringMatching(/^\S+$/),
    }
    expect(http.post).toHaveBeenCalledWith(path + 'confirm', expected, silent)
    expect(await dialog()).toContain('一键切回经典模式')
    expect(await dialog()).toContain('当前使用：新版分集模式')
    expect(http.get).toHaveBeenCalledTimes(3)
    await state.submit()
    expect(http.post.mock.calls[1]).toEqual([path + 'rollback', {
      task_uid: 'uid-a', expected_route_epoch: 4, idempotency_key: expect.stringMatching(/^\S+$/),
    }, silent])
    expect(invalidateQueries).toHaveBeenCalledTimes(2)
    await state.submit()
    expect(http.post.mock.calls[2][1]).toEqual({ ...expected, expected_route_epoch: 5 })
    expect(new Set(http.post.mock.calls.map(([, body]) => body.idempotency_key)).size).toBe(3)
    expect(toast.success).toHaveBeenCalledTimes(2)
    expect(toast.info).toHaveBeenCalledOnce()
    expect(await dialog()).not.toContain('确认升级')
  })

  it('切回保护模式后明确提示写入已暂停', async () => {
    const protectedView = { ...classic, read_route: 'legacy_protected', phase: 'blocked', route_epoch: 5 }
    http.get.mockResolvedValueOnce({ data: active }).mockResolvedValueOnce({ data: protectedView })
    http.post.mockResolvedValueOnce({ data: { ...protectedView, action: 'rollback', status: 'committed' } })
    mount()
    await dialog()
    await state.submit()
    expect(toast.info).toHaveBeenCalledWith('已切回经典模式，部分记录待核对，已暂停自动写入')
    expect(toast.success).not.toHaveBeenCalled()
    expect(await dialog()).toContain('已暂停自动写入')
  })

  it('将核对问题翻译成中文，不展示内部信息或提供强制操作', async () => {
    http.get.mockResolvedValueOnce({ data: classic }).mockResolvedValueOnce({ data: {
      ...preview(), can_confirm: false, verification: {
        ...verification, verified: false, blockers: ['EVIDENCE_INCOMPLETE', 'COVERAGE_REGRESSION', 'slot_v2_epoch'],
      },
    } })
    mount()
    const html = await dialog()
    expect(html).toContain('发现以下问题，暂不可升级')
    expect(html).toContain('文件记录还不完整')
    expect(html).toContain('可能少显示部分剧集')
    expect(html).not.toContain('确认升级')
    await state.submit()
    expect(http.post).not.toHaveBeenCalled()
  })

  it.each([{ task_uid: 'uid-b' }, { task_id: 9 }, { route_epoch: 4 }, { binding_version: 9 },
    { phase: 'draining' }, { data_epoch: 8 }, { preview_token: null }, { expires_at: '2000-01-01T00:00:00Z' }])(
    '拒绝错配或失效的核对结果 %j', async delta => {
      http.get.mockResolvedValueOnce({ data: classic }).mockResolvedValueOnce({ data: { ...preview(), ...delta } })
      mount()
      expect(await dialog()).not.toContain('确认升级')
      await state.submit()
      expect(http.post).not.toHaveBeenCalled()
    },
  )

  it('打开时有效的核对结果在过期后不可提交', async () => {
    vi.useFakeTimers()
    http.get.mockResolvedValueOnce({ data: classic }).mockResolvedValueOnce({ data: preview() })
    mount()
    await vi.advanceTimersByTimeAsync(1)
    expect(await dialog()).toContain('确认升级')
    await vi.advanceTimersByTimeAsync(300000)
    expect(await dialog()).toContain('已过期')
    await state.submit()
    expect(http.post).not.toHaveBeenCalled()
  })

  it('读取失败不泄露原因，重新核对时仍尊重服务端的升级限制', async () => {
    http.get.mockRejectedValueOnce(new Error('private legacy epoch'))
      .mockResolvedValueOnce({ data: classic })
      .mockResolvedValueOnce({ data: { ...preview(), can_confirm: false } })
    mount()
    expect(await dialog()).toContain('暂时无法核对分集记录')
    await state.load()
    expect(await dialog()).toContain('当前任务暂未开放升级')
    await state.submit()
    expect(http.post).not.toHaveBeenCalled()
  })

  it.each([{ status: 'rejected' }, { status: 'aborted' }, { status: 'committed', read_route: 'legacy' }])(
    '操作回执未证明已切到新版时不报成功 %j', async result => {
      http.get.mockResolvedValueOnce({ data: classic }).mockResolvedValueOnce({ data: preview() })
      http.post.mockResolvedValueOnce({ data: { ...classic, action: 'activate', reason: 'private digest', ...result } })
      mount()
      await dialog()
      await state.submit()
      expect(await dialog()).not.toContain('确认升级')
      expect(toast.success).not.toHaveBeenCalled()
      expect(invalidateQueries).not.toHaveBeenCalled()
    },
  )

  it.each([classic, active])('只读用户可核对但不能切换 $read_route', async data => {
    auth.permissions = [TASK_READ]
    http.get.mockResolvedValueOnce({ data }).mockResolvedValueOnce({ data: preview() })
    mount()
    const html = await dialog()
    expect(html).toContain('任务编辑权限')
    expect(html).not.toMatch(/确认升级|一键切回/)
    await state.submit()
    expect(http.post).not.toHaveBeenCalled()
  })

  it('切换任务和卸载时取消读取，忽略未能取消的旧核对结果', async () => {
    let finish!: (value: unknown) => void
    http.get.mockResolvedValueOnce({ data: classic })
      .mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
      .mockResolvedValueOnce({ data: { ...active, task_uid: 'uid-b' } })
    mount()
    await vi.waitFor(() => expect(http.get).toHaveBeenCalledTimes(2))
    const oldSignal = http.get.mock.calls[1][1].signal
    task.task_uid = 'uid-b'
    await nextTick()
    expect(oldSignal.aborted).toBe(true)
    finish({ data: preview() })
    expect(await dialog()).toContain('一键切回经典模式')
    expect(state.preview).toBeNull()
    http.get.mockImplementationOnce(() => new Promise(() => {}))
    void state.load()
    app!.unmount()
    app = undefined
    expect(http.get.mock.calls[3][1].signal.aborted).toBe(true)
  })

  it('旧任务的迟到提交结果不会刷新新任务或显示成功', async () => {
    http.get.mockResolvedValueOnce({ data: active }).mockResolvedValueOnce({ data: { ...classic,
      task_uid: 'uid-b', read_route: 'legacy_protected', phase: 'blocked' } })
    let finish!: (value: unknown) => void
    http.post.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    mount()
    await dialog()
    const pending = state.submit()
    task.task_uid = 'uid-b'
    await nextTick()
    finish({ data: { ...classic, action: 'rollback', status: 'committed' } })
    await pending
    expect(await dialog()).toContain('保护中')
    expect(toast.success).not.toHaveBeenCalled()
    expect(invalidateQueries).not.toHaveBeenCalled()
  })

  it('局域网环境能提交，失败不显示后端错误或继续复用核对结果', async () => {
    vi.stubGlobal('crypto', { getRandomValues: crypto.getRandomValues.bind(crypto) })
    http.get.mockResolvedValueOnce({ data: classic }).mockResolvedValueOnce({ data: preview() })
    http.post.mockRejectedValue(new Error('legacy digest epoch'))
    mount()
    await dialog()
    await state.submit()
    await state.submit()
    expect(http.post).toHaveBeenCalledOnce()
    expect(http.post.mock.calls[0][1].idempotency_key).toMatch(/^[a-f0-9]{32}$/)
    expect(await dialog()).toContain('未能确认切换结果')
    expect(toast.error.mock.calls[0][0]).not.toMatch(forbidden)
    expect(toast.success).not.toHaveBeenCalled()
  })
})
