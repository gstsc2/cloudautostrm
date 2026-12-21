import { afterEach, describe, expect, it, vi } from 'vitest'
import { nextTick } from 'vue'
import { http } from '@/api/http'
import Jobs from '../Dl302ReplicaJobsCard.vue'
import Tuning from '../Dl302DriveTuningCard.vue'
import { renderer, root } from './workbenchHost'

vi.mock('@/api/http', () => ({ http: { get: vi.fn(), post: vi.fn() } }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast: { success: vi.fn(), error: vi.fn() } }) }))
let app: ReturnType<typeof renderer.createApp>
const settle = async () => { await new Promise(resolve => setImmediate(resolve)); await nextTick() }
async function click(label: string) {
  const button = root.all().find(n => n.tag === 'button' && n.content.trim() === label)!
  expect(button.props.disabled).toBeFalsy()
  await button.props.onClick()
  await settle()
}
afterEach(() => {
  expect(root.content).not.toMatch(/302\u6743\u91cd|\u7269\u5316\u65b9\u5f0f|Single\x46light|J\x49T|E\x67ress|\u6c38\u4e45|\u514d\u8d39|\u5907\u80ce/)
  const signal = vi.mocked(http.get).mock.lastCall?.[1]?.signal
  app.unmount()
  expect(signal?.aborted).toBe(true)
  vi.resetAllMocks()
})

describe('后台任务与播放分析', () => {
  it('filters, retries, cancels, runs a batch and aborts on unmount', async () => {
    const job = { id: 7, priority: 'P1', state: 'failed', attempts: 2, file_name: '影片.mkv',
      source_account_name: '源', target_account_name: '目标', updated_at: '2026-12-01T03:00:00Z' }
    const data = { items: [job, { ...job, id: 8, state: 'queued' }], summary: { failed: 1, pending: 1 } }
    vi.mocked(http.get).mockResolvedValue({ data })
    vi.mocked(http.post).mockResolvedValue({ data: {} })
    app = renderer.createApp(Jobs)
    app.mount(root)
    await settle()
    expect(root.content).toContain('影片.mkv')
    expect(root.content).toContain('源 → 目标')
    await click('点播时优先复制')
    await click('失败')
    expect(vi.mocked(http.get).mock.lastCall?.[1]?.params).toMatchObject({ priority: 'P1', state: 'failed' })
    await click('重试')
    await click('取消')
    await click('立即执行一批')
    expect(vi.mocked(http.post).mock.calls.map(c => c[0].split('replica-jobs/')[1])).toEqual(['7/retry', '8/cancel', 'run-once'])
    const signal = vi.mocked(http.get).mock.lastCall?.[1]?.signal
    expect(signal?.aborted).toBe(false)
  })

  it('displays an empty queue', async () => {
    vi.mocked(http.get).mockResolvedValue({ data: { items: [], summary: {} } })
    app = renderer.createApp(Jobs)
    app.mount(root)
    await settle()
    expect(root.content).toContain('暂无待处理的后台复制或影片核对任务')
  })

  it('distinguishes delivered, confirmed and unknown and applies the selected window revision', async () => {
    const applied = vi.fn()
    const drive = { drive_type: '115', total_requests: 10, sample_sufficient: true,
      link_delivery_rate: .8, confirmed_playback_rate: .3, unknown_rate: .5,
      suggestions: [{ id: '168:115:cold-1', title: '检查主号', can_apply: true }] }
    const data = { hours: 24, revision: 4, routing_revision: 'route-1', drives: [drive, { drive_type: 'quark', sample_sufficient: false, suggestions: [] }] }
    vi.mocked(http.get).mockResolvedValueOnce({ data }).mockResolvedValueOnce({ data: { ...data, hours: 168, routing_revision: 'route-2' } })
    vi.mocked(http.post).mockResolvedValue({ data: { tuning: { ...data, drives: [] } } })
    app = renderer.createApp(Tuning, { onApplied: applied })
    app.mount(root)
    await settle()
    expect(root.content).toMatch(/获取链接成功率80%.*确认开始播放的比例30%.*播放结果未知50%/)
    expect(root.content).toContain('播放记录还不够')
    expect(vi.mocked(http.get).mock.lastCall?.[1]?.params.hours).toBe(24)
    await click('近 7 天')
    expect(vi.mocked(http.get).mock.lastCall?.[1]?.params.hours).toBe(168)
    await click('一键应用此建议')
    expect(vi.mocked(http.post).mock.lastCall?.[1]).toEqual({
      suggestion_id: '168:115:cold-1', expected_revision: 4, expected_routing_revision: 'route-2',
    })
    expect(applied).toHaveBeenCalledOnce()
    expect(root.content).not.toContain('检查主号')
  })
})
