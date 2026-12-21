import { afterEach, expect, it, vi } from 'vitest'
import { nextTick, reactive, ref, type Component } from 'vue'
import { renderer, root, type ElementNode } from '../dl302/__tests__/workbenchHost'
import { validateStrmOrigin } from '../dl302/strmOrigin'
import { hasAnyDirtySettings, useSettingsDirtyGuard } from '@/composables/useSettingsDirtyGuard'
import Migrate from '../dl302/StrmPlatformMigrateCard.vue'
import Sidecar from '../dl302/StrmSidecarMirrorPanel.vue'
import CategoryRules from '../../monitor/CategoryRulesSection.vue'
import IdentifyWords from '../system/IdentifyWordsSection.vue'
import Tasks from '../../monitor/OrganizeTasksSection.vue'
import Dedup from '../../mediaTargets/LibraryDedupSection.vue'
import Canvas from '../../workflows/WorkflowCanvas.vue'

const { preview, poll, execute, confirm } = vi.hoisted(() => ({
  preview: vi.fn(), poll: vi.fn(), execute: vi.fn(), confirm: vi.fn(),
}))
vi.mock('vue-router', () => ({ useRouter: () => ({}), useRoute: () => ({ query: {} }), onBeforeRouteLeave: vi.fn() }))
vi.mock('@/api/http', () => ({ http: {} }))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ permissions: ['task:read', 'task:write'] }) }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }) }))
vi.mock('@/composables/useConfirmDialog', () => ({ useConfirmDialog: () => ({ confirm }) }))
vi.mock('@/composables/useLicensePolicy', () => ({ useLicensePolicy: () => ({ status: ref(null), isPro: ref(true) }) }))
vi.mock('@/components/ui/BaseModal.vue', () => ({ default: () => null }))
vi.mock('../../monitor/MonitorModal.vue', () => ({ default: () => null }))
vi.mock('../../monitor/OrganizeRunDrawer.vue', () => ({ default: () => null }))
vi.mock('@/hooks/queries/extensions', () => ({ useDriveAccountsQuery: () => ({ data: ref([]) }) }))
vi.mock('@/hooks/queries/settings', () => ({ useNamingCenterAdvancedQuery: () => ({ data: ref({}) }) }))
vi.mock('@/api/systemSettings', () => ({ fetchDramaQualityPolicy: async () => ({}) }))
vi.mock('@/api/libraryGovernance', () => ({ fetchLibraryDedupJob: async () => ({ job: null }) }))
vi.mock('@/api/monitorOrganize', () => ({
  fetchCategoryRules: vi.fn(async () => ({ movie: [{ name: '甲' }, { name: '乙' }], tv: [{ name: '剧' }] })),
  saveCategoryRules: async data => data,
  fetchGlobalIdentifyWords: vi.fn(async () => ({ rules: [{ pattern: '旧词', replacement: '新词' }] })),
  fetchLearnedAliases: async () => ({ items: [], blocked_keys: [] }),
  fetchEpisodeMode: async () => ({}),
  fetchMonitorSources: async () => [
    { id: 1, dir_path: '/转存目录/CMS' }, { id: 2, source_path: '/来源/CMS' }, { id: 3, watch_path: '/监控/CMS' },
  ],
  fetchOrganizeTasks: async () => [1, 2, 3, 4].map(id => ({ id, name: '任务' + id, enabled: true, source_id: id, target_root: '/库' })),
}))
vi.mock('@/api/workflows', () => ({
  startWorkflowStepTrial: async () => ({ job_id: 'trial' }),
  fetchWorkflowStepTrial: async () => ({ status: 'success', summary: '本次条件成立' }),
}))
vi.mock('@/api/dl302', () => ({
  fetchActiveStrmPlatformMigrateJob: async () => ({}),
  fetchActiveStrmPlatformMigratePreviewJob: async () => ({}),
  submitStrmPlatformMigratePreviewJob: preview,
  fetchStrmPlatformMigratePreviewJob: poll,
  submitStrmPlatformMigrateJob: execute,
}))
vi.mock('../dl302/useDl302State', () => ({
  useDl302Context: () => ({
    canWrite: ref(true), strmSyncAccountId: ref(''), sidecarMirrorMaxFiles: ref(200),
    sidecarMirrorCategories: ref([]), sidecarMirrorStatus: ref(null),
  }),
}))

let app: ReturnType<typeof renderer.createApp> | undefined
afterEach(() => {
  app?.unmount()
  app = undefined
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.clearAllMocks()
})

async function mount(component: Component, props = {}) {
  app = renderer.createApp(component, props)
  app.component('RouterLink', () => null)
  app.mount(root)
  await new Promise(resolve => setImmediate(resolve))
}
const nodes = (tag: string) => root.all().filter(n => n.tag === tag)
const button = (label: string) => nodes('button').find(n => n.content.includes(label))!
async function click(label: string) {
  const target = button(label)
  expect(target.props.disabled).toBeFalsy()
  await target.props.onClick()
  await nextTick()
}
async function input(node: ElementNode, value: string) {
  node.value = value
  node.props.onInput({ target: node })
  await nextTick()
}
async function choose(node: ElementNode, value: string) {
  for (const option of node.options) option.selected = option.value === value
  node.dispatchEvent(new Event('change'))
  await nextTick()
}

const completed = { job: {
  job_id: 'quark', mode: 'rewrite_strm', status: 'completed', finished: true,
  result: { writable: true, counts: { already_migrated: 308 }, message: '夸克预演完成' },
} }
const props = { canWrite: true, defaultStrmRootDir: '/strm/夸克', accounts: [
  { id: 1, name: '夸克', drive_type: 'quark' }, { id: 2, name: '115', drive_type: '115' },
] }
function expectInvalidated() {
  expect(root.content).not.toContain('夸克预演完成')
  expect(button('步骤 2').props.disabled).toBeTruthy()
}

it('requires a fresh rewrite preview for each account, directory, prefix and mode', async () => {
  preview.mockResolvedValue(completed)
  await mount(Migrate, props)
  expectInvalidated()
  await choose(nodes('select')[0], '1')
  await click('步骤 1')
  expect(preview).toHaveBeenCalledWith(expect.objectContaining({ account_ids: [1] }))
  expect(root.content).toContain('已就绪 308')
  expect(button('步骤 2').props.disabled).toBeFalsy()
  await choose(nodes('select')[0], '2')
  expectInvalidated()
  await click('步骤 1')
  await input(nodes('input')[0], '/strm/115')
  expectInvalidated()
  await click('步骤 1')
  await click('手动路径对齐微调')
  await input(nodes('input').find(n => n.props.placeholder === '留空自动探测')!, 'Emby/')
  expectInvalidated()
  await click('步骤 1')
  await click('仅替换本机')
  await click('原地改写 .strm（保 NFO）')
  expectInvalidated()
})

it('ignores a late poll even if the user edits the directory back to its previous value', async () => {
  await mount(Migrate, props)
  preview.mockResolvedValueOnce({ job: { ...completed.job, finished: false, status: 'running', result: null } })
  let finish!: (data: typeof completed) => void
  poll.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
  await click('步骤 1')
  await input(nodes('input')[0], '/strm/115')
  await input(nodes('input')[0], props.defaultStrmRootDir)
  finish(completed)
  await nextTick()
  await nextTick()
  expectInvalidated()
})

it('rechecks the preview when execution is confirmed', async () => {
  await mount(Migrate, props)
  preview.mockResolvedValueOnce(completed)
  await click('步骤 1')
  confirm.mockImplementationOnce(async () => { await input(nodes('input')[0], '/new'); return true })
  await click('步骤 2')
  expect(confirm).toHaveBeenCalledOnce()
  expect(execute).not.toHaveBeenCalled()
})

it.each(['?q=1', '/#section', '?', '#', '/sub', '/a/..'])('rejects non-origin suffix %s', suffix => {
  expect(validateStrmOrigin('https://nas:5115' + suffix).error).toBeTruthy()
  expect(validateStrmOrigin('https://nas:5115/').error).toBe('')
  expect(validateStrmOrigin('http://[::1]:5226').warning).toContain('5226')
})

it('routes a language chip to the row containing the focused target path and guards edits', async () => {
  vi.stubGlobal('Document', class {})
  vi.stubGlobal('ShadowRoot', class {})
  await mount(CategoryRules)
  expect(hasAnyDirtySettings()).toBe(false)
  const rows = nodes('tr').filter(row => row.all().some(n => n.tag === 'input'))
  const fields = (index: number) => rows[index].all().filter(n => n.tag === 'input')
  rows[1].props.onFocusin({ target: fields(1)[1] })
  await click('韩语 (ko)')
  expect(fields(1)[3].value).toBe('ko')
  expect(fields(0)[3].value).toBe('')
  expect(hasAnyDirtySettings()).toBe(true)
  await click('保存')
  expect(hasAnyDirtySettings()).toBe(false)
})

it.each([
  { id: 'FW-002', component: CategoryRules, section: '分类规则', action: '重新加载', api: 'fetchCategoryRules', original: '' },
  { id: 'FW-003', component: IdentifyWords, section: '识别词', action: '刷新', api: 'fetchGlobalIdentifyWords', original: '新词' },
] as const)('$id confirms before replacing dirty $section', async ({ component, section, action, api, original }) => {
  vi.stubGlobal('Document', class {})
  vi.stubGlobal('ShadowRoot', class {})
  const fetchRules = (await import('@/api/monitorOrganize'))[api]
  await mount(component)
  await click(action)
  expect(confirm).not.toHaveBeenCalled()
  expect(fetchRules).toHaveBeenCalledTimes(2)
  const field = nodes('input').find(n => component === CategoryRules
    ? n.props.placeholder === '电影/动画电影' : n.value === original)!
  if (component === CategoryRules) {
    field.value = '草稿'
    field.dispatchEvent(new Event('input'))
    await nextTick()
  } else await input(field, '草稿')
  expect(hasAnyDirtySettings()).toBe(true)
  confirm.mockResolvedValueOnce(false).mockResolvedValueOnce(true)
  await click(action)
  expect(confirm).toHaveBeenCalledWith(expect.objectContaining({ title: expect.stringContaining(section) }))
  expect(fetchRules).toHaveBeenCalledTimes(2)
  expect(field.value).toBe('草稿')
  expect(hasAnyDirtySettings()).toBe(true)
  await click(action)
  expect(fetchRules).toHaveBeenCalledTimes(3)
  expect(nodes('input').some(n => n.value === '草稿')).toBe(false)
  expect(hasAnyDirtySettings()).toBe(false)
})

it('keeps identify word edits on cancel and restores saved words on discard', async () => {
  await mount(IdentifyWords)
  const { confirmLeaveIfDirty } = useSettingsDirtyGuard()
  expect(hasAnyDirtySettings()).toBe(false)
  const pattern = nodes('input').find(n => n.value === '旧词')!
  await input(pattern, '改动')
  confirm.mockResolvedValueOnce(false).mockResolvedValueOnce(true)
  expect(await confirmLeaveIfDirty()).toBe(false)
  expect(pattern.value).toBe('改动')
  expect(await confirmLeaveIfDirty()).toBe(true)
  await nextTick()
  expect(pattern.value).toBe('旧词')
  expect(hasAnyDirtySettings()).toBe(false)
})

it('searches linked source paths, including display paths and aliases, case-insensitively', async () => {
  await mount(Tasks)
  const search = nodes('input').find(n => n.props.placeholder?.includes('源路径'))!
  for (const [query, ids] of [['/转存目录', [1]], ['来源', [2]], ['监控', [3]], [' cms ', [1, 2, 3]], ['任务4', [4]]] as const) {
    await input(search, query)
    expect(nodes('article').map(n => n.all().find(el => el.tag === 'h3')!.content)).toEqual(ids.map(id => '任务' + id))
  }
})

it('explains what each dedup mode matches and flags non-hash candidates for review', async () => {
  await mount(Dedup)
  const mode = nodes('select').find(n => n.options.some(o => o.value === 'exact_hash'))!
  expect(nodes('p')[0].content).toContain('同哈希 + 同体积')
  await choose(mode, 'same_work_same_size')
  expect(nodes('p')[0].content).toMatch(/同作品.*同集.*相同体积.*不校验哈希.*核对/)
  expect(nodes('p')[0].content).not.toMatch(/同哈希|100%/)
  await choose(mode, 'both')
  expect(nodes('p')[0].content).toMatch(/优先.*缺少哈希.*核对/)
})

it('aligns native numeric steps with the mirror default and maximum', async () => {
  await mount(Sidecar)
  const { value, min, max, step } = nodes('input').find(n => n.props.type === 'number')!.props
  expect(Number(value)).toBe(200)
  expect(Number(max)).toBe(2000)
  for (const n of [value, max]) expect((Number(n) - Number(min)) % Number(step)).toBe(0)
})

it('clears a step trial after a threshold edit, including while polling', async () => {
  const step = reactive({ id: 'step_1', type: 'condition', enabled: true, config: { value: 0 } })
  await mount(Canvas, { flow: { steps: [step], trigger_type: 'manual', trigger_config: {} }, results: [], locked: false, canRun: true })
  vi.useFakeTimers()
  await click('一键试跑')
  await vi.advanceTimersByTimeAsync(500)
  expect(root.content).toContain('本次条件成立')
  step.config.value = 999
  await nextTick()
  expect(root.content).not.toContain('试跑 ·')
  await click('一键试跑')
  step.config.value = 0
  await nextTick()
  await vi.advanceTimersByTimeAsync(500)
  expect(root.content).not.toContain('试跑 ·')
})
