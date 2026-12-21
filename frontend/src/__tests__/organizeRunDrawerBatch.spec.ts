import { afterEach, expect, it, vi } from 'vitest'
import { h, nextTick } from 'vue'
import { renderer, root, type ElementNode } from '@/components/business/settings/dl302/__tests__/workbenchHost'
import OrganizeRunDrawer from '@/components/business/monitor/OrganizeRunDrawer.vue'

const { batch, detail, board, overrides, toast, changed } = vi.hoisted(() => ({
  batch: vi.fn(), detail: vi.fn(), board: vi.fn(), overrides: vi.fn(), changed: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() },
}))
vi.mock('vue', async original => ({
  ...await original<typeof import('vue')>(),
  createStaticVNode: (html: string) => h('span', html),
}))
vi.mock('@/api/http', () => ({ http: {} }))
vi.mock('@/api/monitorOrganize', () => ({
  fetchOrganizeTaskRuns: async () => [{ id: 42, status: 'success' }, { id: 43, status: 'success' }],
  fetchOrganizeRunDetail: detail, fetchOrganizeRunBoard: board, fetchTaskOverrides: overrides,
  batchOverridePlanItems: batch,
}))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ permissions: ['task:write'] }) }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast }) }))
vi.mock('@/components/ui/button', () => ({ Button: 'button' }))
vi.mock('@/components/ui/BaseModal.vue', () => ({
  default: { template: '<section><slot name="header-extra" /><slot /></section>' },
}))
vi.mock('@/components/business/monitor/MonitorModal.vue', () => ({
  default: { props: ['open', 'title'], template: '<section v-if="open">{{ title }}<slot name="footer" /></section>' },
}))
vi.mock('@/components/business/monitor/IdentifyOverrideDrawer.vue', () => ({ default: () => null }))

const episodes = Array.from({ length: 13 }, (_, i) => i + 1)
const item = (id: number, status = 'needs_confirm') => ({ id, status, origin_name: `文件${id}` })
const items = [...episodes.map(id => item(id)), item(14, 'planned'), item(15), item(16, 'applied')]
const confirmed = (ids: number[]) => ({ updated: ids.length, items: ids.map(id => item(id, 'planned')) })
const settle = () => new Promise(resolve => setImmediate(resolve))
const button = (label: string) => root.all().find(n => n.tag === 'button' && n.content.trim() === label)!
const checkbox = (label: string) => root.all().find(n => n.tag === 'input' && n.props['aria-label'] === label)!
const toolbar = () => root.all().find(n => n.tag === 'label' && n.content.includes('全选当前'))!.children
  .find(n => n.tag === 'input')!
async function toggle(node: ElementNode) {
  expect(node.props.disabled).toBeFalsy()
  node.props.onChange()
  await nextTick()
}

let app: ReturnType<typeof renderer.createApp>
async function mount() {
  detail.mockResolvedValue({ id: 42, status: 'success', items })
  board.mockResolvedValue({
    run_id: 42, precheck: { needs_confirm: 14 },
    works: [
      { work_key: 'a', title: '现在就出发', media_type: 'tv', seasons: [
        { season: 3, items: [items[13], items[15]] }, { season: 4, items: items.slice(0, 13) },
      ] },
      { work_key: 'b', title: '另一部作品', seasons: [{ season: 1, items: [items[14]] }] },
    ],
  })
  overrides.mockResolvedValue([])
  app = renderer.createApp(OrganizeRunDrawer, {
    open: true, taskId: 7, taskName: '整理', selectedRunId: 42, onChanged: changed,
  })
  app.mount(root)
  await settle()
}
afterEach(() => {
  app.unmount()
  vi.resetAllMocks()
})

it('全选当前只选择筛选后的项目，明细表头和工具栏同步全选、半选和取消', async () => {
  await mount()
  await toggle(toolbar())
  expect(root.content).toContain('已选 15 项')
  button('待确认 (14)').props.onClick()
  await nextTick()
  expect(root.content).not.toContain('已选')
  expect(root.content).toContain('全选当前 (14)')
  await toggle(toolbar())
  expect(toolbar().props.checked).toBe(true)
  expect(root.content).toContain('已选 14 项')
  await toggle(toolbar())
  expect(toolbar().props.checked).toBe(false)
  await toggle(checkbox('选择 文件1'))
  button('明细表').props.onClick()
  await nextTick()
  expect(checkbox('全选当前明细').props.indeterminate).toBe(true)
  expect(toolbar().props.indeterminate).toBe(true)
  await toggle(checkbox('全选当前明细'))
  expect(toolbar().props.checked).toBe(true)
  expect(toolbar().props.indeterminate).toBe(false)
  expect(checkbox('选择 文件14')).toBeUndefined()
  await toggle(toolbar())
  expect(checkbox('全选当前明细').props.checked).toBe(false)
  expect(button('批量确认通过').props.disabled).toBe(true)
})

it('已执行的条目仍可查看，作品、工具栏和明细表头全选均跳过它', async () => {
  await mount()
  const completed = () => checkbox('选择 文件16')
  expect(completed().props.disabled).toBe(true)
  expect(completed().props.title).toBe('已执行完成，无需重复校对')
  expect(root.content).toContain('全选当前 (15)')
  await toggle(checkbox('全选本作品：现在就出发'))
  expect(root.content).toContain('已选 14 项')
  expect(completed().props.checked).toBe(false)
  await toggle(toolbar())
  expect(toolbar().props.checked).toBe(true)
  expect(completed().props.checked).toBe(false)
  button('明细表').props.onClick()
  await nextTick()
  expect(completed().props.disabled).toBe(true)
  await toggle(checkbox('全选当前明细'))
  await toggle(checkbox('全选当前明细'))
  expect(completed().props.checked).toBe(false)
  const ids = [...episodes, 14, 15]
  batch.mockResolvedValueOnce(confirmed(ids))
  button('批量确认通过').props.onClick()
  await settle()
  expect(batch).toHaveBeenCalledExactlyOnceWith(7, 42, { item_ids: ids, locked: true, skip: false })
})

it.each([
  { result: [item(1, 'planned'), item(2)], message: '已确认 1 条；另有 1 条缺少片名/季集信息，仍需点「纠正」补充' },
  { result: [item(1), item(2)], message: '选中的 2 条均缺少片名或季集信息，请先点「纠正」补全后再确认' },
  { result: [], message: '没有可批量确认的待处理计划项' },
])('批量确认按返回结果提示「$message」', async ({ result, message }) => {
  await mount()
  detail.mockResolvedValueOnce({ id: 42, status: 'success', items: [item(1, 'skipped'), item(2)] })
  button('刷新').props.onClick()
  await settle()
  await toggle(toolbar())
  batch.mockResolvedValueOnce({ updated: result.length, items: result })
  button('批量确认通过').props.onClick()
  await settle()
  expect(batch).toHaveBeenCalledExactlyOnceWith(7, 42, { item_ids: [1, 2], locked: true, skip: false })
  expect(toast.info).toHaveBeenCalledExactlyOnceWith(message)
  expect(toast.success).not.toHaveBeenCalled()
  expect(toast.error).not.toHaveBeenCalled()
})

it('作品全选跨季生效，取消时保留其他作品的选择', async () => {
  await mount()
  await toggle(checkbox('选择 文件15'))
  await toggle(checkbox('选择 文件1'))
  const work = () => checkbox('全选本作品：现在就出发')
  expect(work().props.indeterminate).toBe(true)
  await toggle(work())
  expect(work().props.checked).toBe(true)
  expect(checkbox('选择 文件14').props.checked).toBe(true)
  expect(toolbar().props.checked).toBe(true)
  await toggle(work())
  expect(root.content).toContain('已选 1 项')
  expect(checkbox('全选本作品：另一部作品').props.checked).toBe(true)
  expect(toolbar().props.indeterminate).toBe(true)
})

it('一键确认本作品的 13 集，不打开编辑弹窗，成功后清空选择并刷新', async () => {
  await mount()
  expect(button('批量确认通过').props.disabled).toBe(true)
  button('待确认 (14)').props.onClick()
  await nextTick()
  await toggle(checkbox('全选本作品：现在就出发'))
  const pending = Promise.withResolvers<ReturnType<typeof confirmed>>()
  batch.mockReturnValueOnce(pending.promise)
  expect(button('批量确认通过').props.disabled).toBe(false)
  button('批量确认通过').props.onClick()
  await nextTick()
  expect(batch).toHaveBeenCalledExactlyOnceWith(7, 42, { item_ids: episodes, locked: true, skip: false })
  expect(root.content).not.toContain('批量人工校对')
  expect(button('确认中…').props.disabled).toBe(true)
  expect(button('批量换绑 / 改季 / 跳过').props.disabled).toBe(true)
  pending.resolve(confirmed(episodes))
  await settle()
  expect(toast.success).toHaveBeenCalledWith('已批量确认并锁定 13 条计划项，可点右上角「立即执行」整理')
  expect(root.content).not.toContain('已选')
  expect(toolbar().props.checked).toBe(false)
  expect(detail).toHaveBeenCalledTimes(2)
  expect(board).toHaveBeenCalledTimes(2)
  expect(overrides).toHaveBeenCalledTimes(2)
  expect(changed).toHaveBeenCalledOnce()
})

it('批量编辑保存时禁用确认，提交失败后保留勾选以便重试', async () => {
  await mount()
  await toggle(checkbox('选择 文件1'))
  button('批量换绑 / 改季 / 跳过').props.onClick()
  await nextTick()
  const pending = Promise.withResolvers<ReturnType<typeof confirmed>>()
  batch.mockReturnValueOnce(pending.promise)
  button('应用批量校对').props.onClick()
  await nextTick()
  expect(button('批量确认通过').props.disabled).toBe(true)
  pending.reject(new Error())
  await settle()
  button('取消').props.onClick()
  await nextTick()
  batch.mockRejectedValueOnce(new Error())
  button('批量确认通过').props.onClick()
  await settle()
  expect(toast.error).toHaveBeenLastCalledWith('批量确认失败')
  expect(checkbox('选择 文件1').props.checked).toBe(true)
  expect(button('批量确认通过').props.disabled).toBe(false)
})

async function switchRun() {
  detail.mockResolvedValue({ id: 43, status: 'success', items: [item(99)] })
  board.mockResolvedValue({ run_id: 43, precheck: {}, works: [
    { work_key: 'c', title: '新作品', seasons: [{ season: 1, items: [item(99)] }] },
  ] })
  root.all().find(n => n.tag === 'tr' && n.content.includes('#43'))!.props.onClick()
  await settle()
}

it('刷新时剔除已移除的项目，切换运行后不沿用之前的选择', async () => {
  await mount()
  await toggle(toolbar())
  detail.mockResolvedValueOnce({ id: 42, status: 'success', items: [item(1), item(3, 'applied')] })
  button('刷新').props.onClick()
  await settle()
  expect(root.content).toContain('已选 1 项')
  expect(checkbox('选择 文件2')).toBeUndefined()
  expect(checkbox('选择 文件3').props.checked).toBe(false)
  await switchRun()
  expect(button('批量确认通过').props.disabled).toBe(true)
  await toggle(toolbar())
  batch.mockResolvedValueOnce(confirmed([99]))
  button('批量确认通过').props.onClick()
  await settle()
  expect(batch).toHaveBeenCalledExactlyOnceWith(7, 43, { item_ids: [99], locked: true, skip: false })
})

it('确认请求返回时已切换运行，只刷新锁定记录，不跳回旧看板', async () => {
  await mount()
  await toggle(toolbar())
  const pending = Promise.withResolvers<ReturnType<typeof confirmed>>()
  batch.mockReturnValueOnce(pending.promise)
  button('批量确认通过').props.onClick()
  await switchRun()
  pending.resolve(confirmed([...episodes, 14, 15]))
  await settle()
  expect(detail).toHaveBeenCalledTimes(2)
  expect(board).toHaveBeenCalledTimes(2)
  expect(overrides).toHaveBeenCalledTimes(2)
  expect(root.content).toContain('运行 #43')
  expect(checkbox('选择 文件99').props.checked).toBe(false)
})
