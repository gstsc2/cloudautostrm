import { afterEach, expect, it, vi } from 'vitest'
import { createSSRApp, nextTick, ssrContextKey } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { renderer, root } from '@/components/business/settings/dl302/__tests__/workbenchHost'
import TaskExecutionLogDialog from '@/components/business/drama/TaskExecutionLogDialog.vue'
import { searchHint } from '@/components/business/drama/taskActivity'
import type { TaskItem } from '@/types/tasks'

const api = vi.hoisted(() => ({
  fetchTaskExecutions: vi.fn(),
  fetchTaskExecutionFiles: vi.fn(),
  fetchTaskExecutionLogs: vi.fn(),
}))
vi.mock('@/api/tasks', () => api)
vi.mock('@/api/opsCenter', () => ({ fetchOperationLogDetail: vi.fn().mockResolvedValue(null) }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast: {} }) }))
vi.mock('@/components/ui/BaseModal.vue', () => ({
  default: { inheritAttrs: false, setup: (_props: unknown, { slots }: any) => () => slots.default() },
}))

afterEach(() => vi.clearAllMocks())

it('shows search status before the first transfer without exposing internal reasons', () => {
  const hint = (auto_search: Record<string, unknown>) =>
    searchHint({ enabled: true, shareurl: '', extra: { auto_search } })
  expect(hint({})).toBe('尚未执行')
  expect(hint({ pending_initial_search: true })).toBe('搜源中…')
  expect(hint({ last_search_reason: 'no_candidates' })).toBe('已搜源，暂未找到')
  expect(hint({ last_search_status: 'success' })).toBe('已找到分享链接')
  expect(hint({ last_search_reason: 'magnet_offline_submitted' })).toBe('已提交磁力下载')
  expect(hint({ last_search_status: 'failed' })).toBe('搜源未成功')
})

it('renders all four badges and only requests file and step details for a real transfer', async () => {
  const props = { open: true, task: { id: 7, taskname: '山海', savepath: '/追剧' } as TaskItem }
  const row = { status: 'success', started_at: '2026-12-16T12:30:00Z' }
  api.fetchTaskExecutions.mockResolvedValue([
    { ...row, id: -1, event_kind: 'auto_search', status: 'partial', message: '暂未找到可用资源' },
    { ...row, id: -2, event_kind: 'share_repair' },
    { ...row, id: -3, event_kind: 'magnet_fallback' },
    { ...row, id: 1, message: '转存完成' },
  ])
  api.fetchTaskExecutionFiles.mockResolvedValue([])
  api.fetchTaskExecutionLogs.mockResolvedValue([])
  const app = renderer.createApp({ ...TaskExecutionLogDialog, render: () => null }, props)
  app.provide(ssrContextKey, {})
  const state = app.mount(root).$.setupState as Record<string, any>
  try {
    await nextTick()
    const html = () => renderToString(createSSRApp({ ...TaskExecutionLogDialog, setup: () => state }, props))
    const first = await html()
    for (const label of ['自动搜源', '自动换链', '磁力兜底', '转存执行', '未找到新链接', '暂未找到可用资源']) {
      expect(first).toContain(label)
    }
    expect(first).not.toContain('转存文件明细')
    state.handleSelectExec(-2)
    state.handleSelectExec(-3)
    expect(api.fetchTaskExecutionFiles).not.toHaveBeenCalled()
    expect(api.fetchTaskExecutionLogs).not.toHaveBeenCalled()
    state.handleSelectExec(1)
    await nextTick()
    expect(api.fetchTaskExecutionFiles).toHaveBeenCalledWith(1, { limit: 200 })
    expect(api.fetchTaskExecutionLogs).toHaveBeenCalledWith(1, { limit: 300 })
    expect(await html()).toContain('转存文件明细')
  } finally {
    app.unmount()
  }
})
