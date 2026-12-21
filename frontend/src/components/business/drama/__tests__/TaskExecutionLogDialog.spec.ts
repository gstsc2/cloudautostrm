import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { h, nextTick } from 'vue'
import { renderer, root } from '@/components/business/settings/dl302/__tests__/workbenchHost'
import type { TaskItem } from '@/types/tasks'
import TaskExecutionLogDialog from '../TaskExecutionLogDialog.vue'

const fetchTaskExecutions = vi.hoisted(() => vi.fn())
vi.mock('@/api/tasks', () => ({ fetchTaskExecutions }))
vi.mock('@/api/opsCenter', () => ({ fetchOperationLogDetail: vi.fn().mockResolvedValue(null) }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast: {} }) }))
vi.mock('@/components/ui/BaseModal.vue', () => ({
  default: { inheritAttrs: false, setup: (_, { slots }) => () => slots.default() },
}))

function renderDialog(searching = true, open = true) {
  const task = {
    id: 7, taskname: '山海', enabled: true, shareurl: '',
    extra: { auto_search: { pending_initial_search: searching } },
  } as TaskItem
  renderer.render(h(TaskExecutionLogDialog, { open, task }), root)
}

beforeEach(() => {
  vi.useFakeTimers()
  fetchTaskExecutions.mockReset().mockResolvedValue([])
})

afterEach(() => {
  renderer.render(null, root)
  vi.useRealTimers()
})

it('搜源中每三秒静默刷新，等待慢请求并在显示首条记录后停止', async () => {
  const result = Promise.withResolvers<unknown[]>()
  fetchTaskExecutions.mockResolvedValueOnce([]).mockReturnValueOnce(result.promise)
  renderDialog()
  await vi.advanceTimersByTimeAsync(2999)
  expect(fetchTaskExecutions).toHaveBeenCalledTimes(1)
  expect(root.content).toContain('正在后台自动搜源中…')
  expect(root.content).toContain('正在匹配可用网盘资源，完成后会自动刷新显示结果。')
  expect(root.content).not.toContain('暂无追剧记录')

  await vi.advanceTimersByTimeAsync(1)
  expect(fetchTaskExecutions).toHaveBeenCalledTimes(2)
  expect(root.content).toContain('正在后台自动搜源中…')
  await vi.advanceTimersByTimeAsync(6000)
  expect(fetchTaskExecutions).toHaveBeenCalledTimes(2)
  result.resolve([{ id: -1, status: 'success', event_kind: 'auto_search', message: '已找到可用资源' }])
  await vi.advanceTimersByTimeAsync(0)
  expect(root.content).toContain('已找到可用资源')
  expect(root.content).not.toContain('正在后台自动搜源中')
  expect(vi.getTimerCount()).toBe(0)
  await vi.advanceTimersByTimeAsync(6000)
  expect(fetchTaskExecutions).toHaveBeenCalledTimes(2)
})

it('未搜源时保留原有提示且不自动刷新', async () => {
  renderDialog(false)
  await vi.advanceTimersByTimeAsync(9000)
  expect(root.content).toContain('暂无追剧记录，搜源或转存后可在这里查看结果。')
  expect(fetchTaskExecutions).toHaveBeenCalledTimes(1)
  expect(vi.getTimerCount()).toBe(0)
})

it.each(['关闭', '卸载', '搜源结束'])('%s后立即停止自动刷新', async (action) => {
  renderDialog()
  await vi.advanceTimersByTimeAsync(0)
  expect(vi.getTimerCount()).toBe(1)
  if (action === '卸载') renderer.render(null, root)
  else renderDialog(action !== '搜源结束', action !== '关闭')
  await nextTick()
  expect(vi.getTimerCount()).toBe(0)
  await vi.advanceTimersByTimeAsync(6000)
  expect(fetchTaskExecutions).toHaveBeenCalledTimes(1)
})
